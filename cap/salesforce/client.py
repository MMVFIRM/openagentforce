from __future__ import annotations

import csv
import io
import json
import time
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Mapping
from urllib.parse import quote, urlsplit

import httpx

from .auth import SalesforceTokenManager
from .soql import SelectQuery


class SalesforceApiError(RuntimeError):
    def __init__(self, status_code: int, message: str, *, error_code: str | None = None, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.body = body


@dataclass(frozen=True)
class ApiUsage:
    used: int | None
    limit: int | None


class SalesforceClient:
    """Metadata-driven Salesforce REST, Composite and Bulk API 2.0 client."""

    def __init__(self, tokens: SalesforceTokenManager, *, api_version: str = "67.0", transport: httpx.BaseTransport | None = None, timeout: float = 30.0):
        self.tokens = tokens
        self.api_version = api_version.removeprefix("v")
        self.transport = transport
        self.timeout = timeout
        self.last_api_usage = ApiUsage(None, None)

    def _url(self, path: str) -> str:
        token = self.tokens.get_token()
        if path.startswith("http://") or path.startswith("https://"):
            candidate=urlsplit(path); base=urlsplit(token.instance_url)
            if candidate.scheme!="https" or candidate.hostname!=base.hostname or candidate.port not in {None,443}:
                raise SalesforceApiError(400,"Salesforce pagination URL changed origin",error_code="UNSAFE_NEXT_URL")
            return path
        if not path.startswith("/"):
            path = "/" + path
        return token.instance_url + path

    def _parse_usage(self, response: httpx.Response) -> None:
        raw = response.headers.get("Sforce-Limit-Info", "")
        # api-usage=25/15000
        if "api-usage=" in raw:
            try:
                used, limit = raw.split("api-usage=", 1)[1].split(",", 1)[0].split("/", 1)
                self.last_api_usage = ApiUsage(int(used), int(limit))
            except (ValueError, IndexError):
                pass

    @staticmethod
    def _error(response: httpx.Response) -> SalesforceApiError:
        try:
            body = response.json()
        except Exception:
            body = response.text
        error_code = None
        message = response.text[:1000]
        if isinstance(body, list) and body and isinstance(body[0], dict):
            error_code = body[0].get("errorCode")
            message = body[0].get("message") or message
        elif isinstance(body, dict):
            error_code = body.get("errorCode") or body.get("error")
            message = body.get("message") or body.get("error_description") or message
        return SalesforceApiError(response.status_code, str(message), error_code=error_code, body=body)

    def request(self, method: str, path: str, *, params: Mapping[str, Any] | None = None, json_body: Any = None, content: bytes | str | None = None, headers: Mapping[str, str] | None = None, expected: tuple[int, ...] = (200, 201, 204), retries: int = 3) -> httpx.Response:
        refreshed = False
        for attempt in range(retries + 1):
            token = self.tokens.get_token(force=refreshed)
            merged = {"Authorization": f"Bearer {token.access_token}", "Accept": "application/json", **dict(headers or {})}
            with httpx.Client(timeout=self.timeout, transport=self.transport, follow_redirects=False) as client:
                response = client.request(method.upper(), self._url(path), params=params, json=json_body, content=content, headers=merged)
            self._parse_usage(response)
            if response.status_code in expected:
                return response
            if response.status_code == 401 and not refreshed:
                refreshed = True
                continue
            if response.status_code in {429, 500, 502, 503, 504} and attempt < retries:
                retry_after = response.headers.get("Retry-After")
                delay = min(5.0, float(retry_after) if retry_after and retry_after.isdigit() else 0.25 * (2 ** attempt))
                time.sleep(delay)
                continue
            raise self._error(response)
        raise RuntimeError("unreachable")

    @property
    def data_root(self) -> str:
        return f"/services/data/v{self.api_version}"

    def versions(self) -> list[dict[str, Any]]:
        return self.request("GET", "/services/data").json()

    def limits(self) -> dict[str, Any]:
        return self.request("GET", f"{self.data_root}/limits").json()

    def describe_global(self) -> dict[str, Any]:
        return self.request("GET", f"{self.data_root}/sobjects").json()

    def describe(self, object_name: str) -> dict[str, Any]:
        return self.request("GET", f"{self.data_root}/sobjects/{quote(object_name, safe='')}/describe").json()

    def get(self, object_name: str, record_id: str, fields: Iterable[str] | None = None) -> dict[str, Any]:
        params = {"fields": ",".join(fields)} if fields else None
        return self.request("GET", f"{self.data_root}/sobjects/{quote(object_name, safe='')}/{quote(record_id, safe='')}", params=params).json()

    def create(self, object_name: str, values: Mapping[str, Any]) -> dict[str, Any]:
        return self.request("POST", f"{self.data_root}/sobjects/{quote(object_name, safe='')}", json_body=dict(values), expected=(200, 201)).json()

    def update(self, object_name: str, record_id: str, values: Mapping[str, Any]) -> dict[str, Any]:
        self.request("PATCH", f"{self.data_root}/sobjects/{quote(object_name, safe='')}/{quote(record_id, safe='')}", json_body=dict(values), expected=(204,))
        return {"id": record_id, "success": True}

    def upsert(self, object_name: str, external_field: str, external_value: str, values: Mapping[str, Any]) -> dict[str, Any]:
        response = self.request(
            "PATCH", f"{self.data_root}/sobjects/{quote(object_name, safe='')}/{quote(external_field, safe='')}/{quote(str(external_value), safe='')}",
            json_body=dict(values), expected=(200, 201, 204),
        )
        if response.content:
            return response.json()
        return {"external_id": external_value, "success": True, "created": response.status_code == 201}

    def delete(self, object_name: str, record_id: str) -> dict[str, Any]:
        self.request("DELETE", f"{self.data_root}/sobjects/{quote(object_name, safe='')}/{quote(record_id, safe='')}", expected=(204,))
        return {"id": record_id, "deleted": True}

    def query(self, soql: str | SelectQuery, *, include_deleted: bool = False) -> Iterator[dict[str, Any]]:
        statement = soql.render() if isinstance(soql, SelectQuery) else str(soql)
        resource = "queryAll" if include_deleted else "query"
        path = f"{self.data_root}/{resource}"
        params: Mapping[str, Any] | None = {"q": statement}
        while path:
            body = self.request("GET", path, params=params).json()
            for row in body.get("records", []):
                yield row
            next_url = body.get("nextRecordsUrl")
            path = str(next_url) if next_url else ""
            params = None

    def search(self, sosl: str) -> list[dict[str, Any]]:
        return self.request("GET", f"{self.data_root}/search", params={"q": sosl}).json().get("searchRecords", [])

    def composite(self, requests: list[dict[str, Any]], *, all_or_none: bool = True) -> dict[str, Any]:
        if not 1 <= len(requests) <= 25:
            raise ValueError("Salesforce Composite requires 1-25 subrequests")
        result = self.request("POST", f"{self.data_root}/composite", json_body={"allOrNone": all_or_none, "compositeRequest": requests}).json()
        failures = [x for x in result.get("compositeResponse", []) if int(x.get("httpStatusCode", 500)) >= 400]
        if failures and all_or_none:
            raise SalesforceApiError(400, "Salesforce composite transaction failed", error_code="COMPOSITE_FAILURE", body=result)
        return result

    def composite_graph(self, graphs: list[dict[str, Any]]) -> dict[str, Any]:
        if not 1 <= len(graphs) <= 75:
            raise ValueError("Salesforce Composite Graph requires 1-75 graphs")
        for graph in graphs:
            requests=graph.get("compositeRequest") or []
            if not requests or len(requests)>500:
                raise ValueError("each composite graph requires 1-500 nodes")
        return self.request("POST",f"{self.data_root}/composite/graph",json_body={"graphs":graphs}).json()

    def sobject_collection(self, records: list[dict[str, Any]], *, all_or_none: bool = True) -> list[dict[str, Any]]:
        if not 1 <= len(records) <= 200:
            raise ValueError("sObject Collections require 1-200 records")
        body={"allOrNone":all_or_none,"records":records}
        return self.request("POST",f"{self.data_root}/composite/sobjects",json_body=body).json()

    def bulk_ingest_create(self, object_name: str, operation: str, *, external_id_field: str | None = None, line_ending: str = "LF") -> dict[str, Any]:
        body: dict[str, Any] = {"object": object_name, "operation": operation, "contentType": "CSV", "lineEnding": line_ending}
        if external_id_field:
            body["externalIdFieldName"] = external_id_field
        return self.request("POST", f"{self.data_root}/jobs/ingest", json_body=body, expected=(200, 201)).json()

    def bulk_ingest_upload(self, job_id: str, records: Iterable[Mapping[str, Any]]) -> None:
        rows = list(records)
        if not rows:
            raise ValueError("bulk upload requires at least one record")
        fields = sorted({key for row in rows for key in row})
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader(); writer.writerows(rows)
        self.request("PUT", f"{self.data_root}/jobs/ingest/{quote(job_id, safe='')}/batches", content=stream.getvalue(), headers={"Content-Type": "text/csv"}, expected=(201,))

    def bulk_ingest_close(self, job_id: str) -> dict[str, Any]:
        return self.request("PATCH", f"{self.data_root}/jobs/ingest/{quote(job_id, safe='')}", json_body={"state": "UploadComplete"}).json()

    def bulk_job(self, job_id: str, *, kind: str = "ingest") -> dict[str, Any]:
        return self.request("GET", f"{self.data_root}/jobs/{kind}/{quote(job_id, safe='')}").json()

    def bulk_results(self, job_id: str, result_type: str = "successfulResults") -> list[dict[str, str]]:
        if result_type not in {"successfulResults", "failedResults", "unprocessedrecords"}:
            raise ValueError("invalid result type")
        response = self.request("GET", f"{self.data_root}/jobs/ingest/{quote(job_id, safe='')}/{result_type}")
        return list(csv.DictReader(io.StringIO(response.text)))

    def bulk_query_create(self, soql: str) -> dict[str, Any]:
        return self.request("POST", f"{self.data_root}/jobs/query", json_body={"operation": "query", "query": soql, "contentType": "CSV"}, expected=(200, 201)).json()

    def bulk_query_results(self, job_id: str, *, locator: str | None = None, max_records: int = 10000) -> tuple[list[dict[str, str]], str | None]:
        params: dict[str, Any] = {"maxRecords": max_records}
        if locator:
            params["locator"] = locator
        response = self.request("GET", f"{self.data_root}/jobs/query/{quote(job_id, safe='')}/results", params=params)
        next_locator = response.headers.get("Sforce-Locator")
        if next_locator == "null": next_locator = None
        return list(csv.DictReader(io.StringIO(response.text))), next_locator
