from __future__ import annotations

import re
from typing import Any, Mapping

from .client import SalesforceClient
from .schema import SalesforceSchemaCatalog


class SalesforceActionGateway:
    """Schema-aware Salesforce operation preflight and dispatch."""

    def __init__(self, client: SalesforceClient, schema: SalesforceSchemaCatalog):
        self.client=client
        self.schema=schema

    def _validated_composite_request(self, request: Mapping[str, Any]) -> dict[str, Any]:
        cleaned=dict(request)
        method=str(cleaned.get("method") or "").upper()
        url=str(cleaned.get("url") or "")
        if method not in {"GET","POST","PATCH","DELETE"}:
            raise ValueError(f"unsupported Composite method {method}")
        if not url.startswith(self.client.data_root+"/sobjects/") or "://" in url:
            raise ValueError("Composite subrequests are restricted to this Salesforce API version's sObject resources")
        path=url.split("?",1)[0]
        remainder=path[len(self.client.data_root+"/sobjects/"):]
        segments=remainder.split("/") if remainder else []
        if not segments or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",segments[0]):
            raise ValueError("invalid Composite sObject URL")
        object_name=segments[0]
        info=self.schema.object(object_name)
        body=dict(cleaned.get("body") or {})
        if method=="POST":
            if len(segments)!=1:
                raise ValueError("Composite create URL must target an sObject collection")
            cleaned["body"]=self.schema.validate_record(object_name,body,operation="create")
        elif method=="PATCH":
            if len(segments) not in {2,3}:
                raise ValueError("Composite update/upsert URL is invalid")
            if len(segments)==3 and segments[1] not in self.schema.external_id_fields(object_name):
                raise ValueError(f"{object_name}.{segments[1]} is not an external ID field")
            cleaned["body"]=self.schema.validate_record(object_name,body,operation="update")
        elif method=="DELETE":
            if len(segments)!=2 or not info.deletable:
                raise ValueError(f"{object_name} is not deletable or record URL is invalid")
            cleaned.pop("body",None)
        else:
            if len(segments) not in {1,2}:
                raise ValueError("Composite GET URL is invalid")
            cleaned.pop("body",None)
        cleaned["method"]=method
        cleaned["url"]=url
        if not cleaned.get("referenceId"):
            raise ValueError("Composite subrequests require referenceId")
        return cleaned

    def prepare(self, operation: str, args: Mapping[str, Any]) -> dict[str, Any]:
        raw=dict(args)
        obj=str(raw.get("object") or "")
        if operation=="create":
            return {"object":obj,"values":self.schema.validate_record(obj,dict(raw.get("values") or {}),operation="create")}
        if operation=="update":
            return {"object":obj,"record_id":str(raw["record_id"]),"values":self.schema.validate_record(obj,dict(raw.get("values") or {}),operation="update")}
        if operation=="upsert":
            field=str(raw["external_id_field"])
            if field not in self.schema.external_id_fields(obj):
                raise ValueError(f"{obj}.{field} is not an external ID field")
            return {"object":obj,"external_id_field":field,"external_id_value":str(raw["external_id_value"]),"values":self.schema.validate_record(obj,dict(raw.get("values") or {}),operation="upsert")}
        if operation=="delete":
            if not self.schema.object(obj).deletable: raise ValueError(f"{obj} is not deletable")
            return {"object":obj,"record_id":str(raw["record_id"])}
        if operation=="get":
            fields=list(raw.get("fields") or [])
            if fields:
                info=self.schema.object(obj)
                for field in fields:
                    if str(field).split(".",1)[0] not in info.fields: raise ValueError(f"unknown field {obj}.{field}")
            return {"object":obj,"record_id":str(raw["record_id"]),"fields":fields or None}
        if operation=="query":
            statement=str(raw["soql"]).strip()
            if not statement.upper().startswith("SELECT ") or ";" in statement or len(statement)>100000:
                raise ValueError("query action requires one bounded SELECT statement")
            return {"soql":statement,"include_deleted":bool(raw.get("include_deleted",False))}
        if operation=="composite":
            return {"requests":[self._validated_composite_request(item) for item in list(raw["requests"])],"all_or_none":bool(raw.get("all_or_none",True))}
        if operation=="composite_graph":
            graphs=[]
            for raw_graph in list(raw["graphs"]):
                graph=dict(raw_graph)
                graph["compositeRequest"]=[self._validated_composite_request(item) for item in list(graph.get("compositeRequest") or [])]
                graphs.append(graph)
            return {"graphs":graphs}
        if operation=="collection":
            records=[]
            for item in list(raw["records"]):
                record=dict(item)
                attributes=dict(record.pop("attributes",{}) or {})
                object_name=str(attributes.get("type") or "")
                if not object_name: raise ValueError("sObject collection records require attributes.type")
                records.append({"attributes":{"type":object_name},**self.schema.validate_record(object_name,record,operation="create")})
            return {"records":records,"all_or_none":bool(raw.get("all_or_none",True))}
        if operation=="bulk_ingest_create":
            object_name=str(raw["object"])
            bulk_operation=str(raw["bulk_operation"])
            if bulk_operation not in {"insert","update","upsert","delete","hardDelete"}: raise ValueError("invalid Bulk ingest operation")
            info=self.schema.object(object_name)
            if bulk_operation=="insert" and not info.createable: raise ValueError(f"{object_name} is not createable")
            if bulk_operation in {"update","upsert"} and not info.updateable: raise ValueError(f"{object_name} is not updateable")
            if bulk_operation in {"delete","hardDelete"} and not info.deletable: raise ValueError(f"{object_name} is not deletable")
            external_field=raw.get("external_id_field")
            if bulk_operation=="upsert" and (not external_field or str(external_field) not in self.schema.external_id_fields(object_name)):
                raise ValueError("bulk upsert requires a Salesforce external-ID field")
            line_ending=str(raw.get("line_ending","LF"))
            if line_ending not in {"LF","CRLF"}: raise ValueError("Bulk line ending must be LF or CRLF")
            return {"object":object_name,"bulk_operation":bulk_operation,"external_id_field":str(external_field) if external_field else None,"line_ending":line_ending}
        if operation=="bulk_ingest_upload":
            job_id=str(raw["job_id"])
            job=self.client.bulk_job(job_id)
            object_name=str(job.get("object") or "")
            bulk_operation=str(job.get("operation") or "")
            if not object_name or not bulk_operation: raise ValueError("Salesforce bulk job omitted object or operation")
            validated=[]
            for item in list(raw.get("records") or []):
                record=dict(item)
                if bulk_operation in {"delete","hardDelete"}:
                    if not record.get("Id"): raise ValueError("bulk delete records require Id")
                    validated.append({"Id":str(record["Id"])})
                    continue
                identity={}
                if "Id" in record: identity["Id"]=record.pop("Id")
                external_field=job.get("externalIdFieldName")
                if external_field and external_field in record: identity[str(external_field)]=record.pop(str(external_field))
                checked=self.schema.validate_record(object_name,record,operation="create" if bulk_operation=="insert" else "update")
                if bulk_operation=="update" and not identity.get("Id"): raise ValueError("bulk update records require Id")
                if bulk_operation=="upsert" and external_field and external_field not in identity: raise ValueError(f"bulk upsert records require {external_field}")
                validated.append({**identity,**checked})
            if not validated: raise ValueError("bulk upload requires at least one record")
            return {"job_id":job_id,"records":validated}
        if operation=="bulk_ingest_close":
            return {"job_id":str(raw["job_id"])}
        raise ValueError(f"unsupported Salesforce operation: {operation}")

    def execute_prepared(self, operation: str, args: Mapping[str, Any]) -> dict[str, Any]:
        if operation=="create": return self.client.create(str(args["object"]),args["values"])
        if operation=="update": return self.client.update(str(args["object"]),str(args["record_id"]),args["values"])
        if operation=="upsert": return self.client.upsert(str(args["object"]),str(args["external_id_field"]),str(args["external_id_value"]),args["values"])
        if operation=="delete": return self.client.delete(str(args["object"]),str(args["record_id"]))
        if operation=="get": return self.client.get(str(args["object"]),str(args["record_id"]),args.get("fields"))
        if operation=="query": return {"records":list(self.client.query(str(args["soql"]),include_deleted=bool(args.get("include_deleted",False))))}
        if operation=="composite": return self.client.composite(list(args["requests"]),all_or_none=bool(args.get("all_or_none",True)))
        if operation=="composite_graph": return self.client.composite_graph(list(args["graphs"]))
        if operation=="collection": return {"results":self.client.sobject_collection(list(args["records"]),all_or_none=bool(args.get("all_or_none",True)))}
        if operation=="bulk_ingest_create": return self.client.bulk_ingest_create(str(args["object"]),str(args["bulk_operation"]),external_id_field=args.get("external_id_field"),line_ending=str(args["line_ending"]))
        if operation=="bulk_ingest_upload":
            self.client.bulk_ingest_upload(str(args["job_id"]),list(args["records"]))
            return {"job_id":str(args["job_id"]),"uploaded":len(args["records"])}
        if operation=="bulk_ingest_close": return self.client.bulk_ingest_close(str(args["job_id"]))
        raise ValueError(f"unsupported Salesforce operation: {operation}")

    def execute(self, operation: str, args: Mapping[str, Any]) -> dict[str, Any]:
        return self.execute_prepared(operation,self.prepare(operation,args))
