from __future__ import annotations

import io
import json
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

from .auth import SalesforceTokenManager


class PubSubDependencyError(RuntimeError):
    pass


def _messages():
    """Build the Salesforce Pub/Sub v1 protobuf messages dynamically.

    This avoids generated-code drift while using the official wire field numbers.
    """
    file = descriptor_pb2.FileDescriptorProto(name="pubsub_api.proto", package="eventbus.v1", syntax="proto3")

    def msg(name: str):
        m = file.message_type.add(); m.name = name; return m
    def field(m, name, num, typ, *, label=1, type_name=None):
        f = m.field.add(); f.name=name; f.number=num; f.type=typ; f.label=label
        if type_name: f.type_name=type_name
    enum = file.enum_type.add(); enum.name="ReplayPreset"
    for name, number in (("LATEST",0),("EARLIEST",1),("CUSTOM",2)):
        v=enum.value.add(); v.name=name; v.number=number
    producer=msg("ProducerEvent"); field(producer,"id",1,9); field(producer,"schema_id",2,9); field(producer,"payload",3,12)
    consumer=msg("ConsumerEvent"); field(consumer,"event",1,11,type_name=".eventbus.v1.ProducerEvent"); field(consumer,"replay_id",2,12)
    fetch=msg("FetchRequest"); field(fetch,"topic_name",1,9); field(fetch,"replay_preset",2,14,type_name=".eventbus.v1.ReplayPreset"); field(fetch,"replay_id",3,12); field(fetch,"num_requested",4,5); field(fetch,"auth_refresh",5,9)
    fetchr=msg("FetchResponse"); field(fetchr,"events",1,11,label=3,type_name=".eventbus.v1.ConsumerEvent"); field(fetchr,"latest_replay_id",2,12); field(fetchr,"rpc_id",3,9); field(fetchr,"pending_num_requested",4,5)
    sr=msg("SchemaRequest"); field(sr,"schema_id",1,9)
    si=msg("SchemaInfo"); field(si,"schema_json",1,9); field(si,"schema_id",2,9); field(si,"rpc_id",3,9)
    tr=msg("TopicRequest"); field(tr,"topic_name",1,9)
    ti=msg("TopicInfo"); field(ti,"topic_name",1,9); field(ti,"tenant_guid",2,9); field(ti,"can_publish",3,8); field(ti,"can_subscribe",4,8); field(ti,"schema_id",5,9); field(ti,"rpc_id",6,9)
    pool=descriptor_pool.DescriptorPool(); pool.Add(file)
    out={}
    for name in ("ProducerEvent","ConsumerEvent","FetchRequest","FetchResponse","SchemaRequest","SchemaInfo","TopicRequest","TopicInfo"):
        out[name]=message_factory.GetMessageClass(pool.FindMessageTypeByName(f"eventbus.v1.{name}"))
    return out


PB = _messages()


@dataclass(frozen=True)
class PubSubEnvelope:
    topic: str
    schema_id: str
    replay_id: bytes
    payload: dict[str, Any]


class SalesforcePubSubClient:
    """Salesforce Pub/Sub API subscriber using gRPC and Apache Avro."""

    def __init__(self, tokens: SalesforceTokenManager, *, endpoint: str = "api.pubsub.salesforce.com:443"):
        try:
            import grpc  # type: ignore
            import fastavro  # type: ignore
        except ImportError as exc:
            raise PubSubDependencyError("install grpcio and fastavro to use Salesforce Pub/Sub API") from exc
        self.grpc=grpc; self.fastavro=fastavro; self.tokens=tokens; self.endpoint=endpoint
        self.channel=grpc.secure_channel(endpoint, grpc.ssl_channel_credentials())
        self._subscribe=self.channel.stream_stream(
            "/eventbus.v1.PubSub/Subscribe",
            request_serializer=lambda m:m.SerializeToString(),
            response_deserializer=PB["FetchResponse"].FromString,
        )
        self._get_schema=self.channel.unary_unary(
            "/eventbus.v1.PubSub/GetSchema",
            request_serializer=lambda m:m.SerializeToString(),
            response_deserializer=PB["SchemaInfo"].FromString,
        )
        self._get_topic=self.channel.unary_unary(
            "/eventbus.v1.PubSub/GetTopic",
            request_serializer=lambda m:m.SerializeToString(),
            response_deserializer=PB["TopicInfo"].FromString,
        )
        self._schema_cache: dict[str, Any]={}

    def metadata(self):
        token=self.tokens.get_token()
        if not token.org_id:
            raise ValueError("Salesforce org_id is required for Pub/Sub API")
        return (("accesstoken",token.access_token),("instanceurl",token.instance_url),("tenantid",token.org_id))

    def close(self) -> None:
        self.channel.close()

    def get_topic(self, topic: str) -> dict[str, Any]:
        response=self._get_topic(PB["TopicRequest"](topic_name=topic), metadata=self.metadata())
        return {"topic_name":response.topic_name,"tenant_guid":response.tenant_guid,"can_publish":response.can_publish,"can_subscribe":response.can_subscribe,"schema_id":response.schema_id,"rpc_id":response.rpc_id}

    def _schema(self, schema_id: str):
        if schema_id not in self._schema_cache:
            response=self._get_schema(PB["SchemaRequest"](schema_id=schema_id), metadata=self.metadata())
            self._schema_cache[schema_id]=json.loads(response.schema_json)
        return self._schema_cache[schema_id]

    def schema(self, schema_id: str) -> dict[str, Any]:
        return self._schema(schema_id)

    def schema_fields(self, schema_id: str) -> list[dict[str, Any]]:
        """Return the complete ordered Avro field definitions.

        CDC bitmap positions are indexes into the complete record schema, so
        filtering out ChangeEventHeader or bitmap fields would shift positions.
        """
        schema=self._schema(schema_id)
        return [dict(field) for field in schema.get("fields", [])]

    def decode(self, schema_id: str, payload: bytes) -> dict[str, Any]:
        return self.fastavro.schemaless_reader(io.BytesIO(payload), self._schema(schema_id))

    def subscribe(self, topic: str, *, replay_preset: str = "LATEST", replay_id: bytes | None = None, batch_size: int = 10, stop_after: int | None = None) -> Iterator[PubSubEnvelope]:
        presets={"LATEST":0,"EARLIEST":1,"CUSTOM":2}
        try:
            preset=presets[replay_preset.upper()]
        except KeyError as exc:
            raise ValueError("replay_preset must be LATEST, EARLIEST, or CUSTOM") from exc
        if preset == presets["CUSTOM"] and not replay_id:
            raise ValueError("CUSTOM replay requires replay_id")
        if batch_size < 1:
            raise ValueError("batch_size must be positive")

        # Pub/Sub Subscribe is bidirectional. Request another batch only after a
        # response arrives so the client provides actual flow control rather
        # than flooding the request stream.
        flow = threading.Semaphore(1)
        closed = threading.Event()

        def requests():
            first=True
            while not closed.is_set():
                flow.acquire()
                if closed.is_set():
                    return
                yield PB["FetchRequest"](
                    topic_name=topic if first else "",
                    replay_preset=preset if first else 0,
                    replay_id=(replay_id or b"") if first else b"",
                    num_requested=batch_size,
                )
                first=False

        count=0
        try:
            for response in self._subscribe(requests(), metadata=self.metadata()):
                try:
                    for item in response.events:
                        yield PubSubEnvelope(
                            topic,
                            item.event.schema_id,
                            bytes(item.replay_id),
                            self.decode(item.event.schema_id,bytes(item.event.payload)),
                        )
                        count+=1
                        if stop_after is not None and count>=stop_after:
                            return
                finally:
                    if int(response.pending_num_requested)==0:
                        flow.release()
        finally:
            closed.set()
            # Unblock the request generator if it is waiting as the stream ends.
            flow.release()
