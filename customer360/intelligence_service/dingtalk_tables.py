"""Application-authenticated DingTalk AI Table transport and value validation.

Business field names and values are preserved. This module only implements the
documented native API representation; it does not interpret analysis or repair it.
"""

import json
from datetime import datetime
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class TableApiError(RuntimeError):
    def __init__(self, code, *, retryable=False):
        super().__init__("DingTalk AI Table: " + code)
        self.code = code
        self.retryable = retryable


def timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if not isinstance(value, str):
        raise ValueError("A table date must be an ISO timestamp or epoch milliseconds.")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("A table date must include its timezone.")
    return round(parsed.timestamp() * 1000)


def validate_field_definitions(fields):
    if not isinstance(fields, list) or not fields:
        raise ValueError("Table fields must be a nonempty list.")
    names = set()
    for field in fields:
        if (not isinstance(field, dict) or set(field) - {"name", "type", "property"}
                or not isinstance(field.get("name"), str) or not field["name"].strip()
                or field["name"] in names
                or field.get("type") not in {"text", "number", "currency", "date", "url", "singleSelect", "multipleSelect"}
                or not isinstance(field.get("property", {}), dict)):
            raise ValueError("Unsupported or duplicated native table field definition.")
        names.add(field["name"])
        if field["type"] in {"singleSelect", "multipleSelect"}:
            choices = field.get("property", {}).get("choices")
            if not isinstance(choices, list) or not choices or any(not isinstance(c, dict) or not isinstance(c.get("name"), str) for c in choices):
                raise ValueError("Select fields require explicit approved choices.")




def check_fields(values, fields):
    """Reject unsupported/missing values before any write; never fill defaults."""
    definitions = {field["name"]: field for field in fields}
    if not isinstance(values, dict) or set(values) != set(definitions):
        raise ValueError("Analysis fields do not match the approved table contract.")
    for name, value in values.items():
        if value is None:
            continue
        field = definitions[name]
        kind = field["type"]
        valid = False
        if kind == "text":
            valid = isinstance(value, str)
        elif kind in {"number", "currency"}:
            valid = isinstance(value, (int, float)) and not isinstance(value, bool) and Decimal(str(value)).is_finite()
        elif kind in {"singleSelect", "multipleSelect"}:
            options = {item["name"] for item in field.get("property", {}).get("choices", [])}
            selected = [value] if kind == "singleSelect" else value
            valid = isinstance(selected, list) and all(isinstance(v, str) and v in options for v in selected)
            valid = valid and len(selected) == len(set(selected))
        elif kind == "date":
            timestamp(value)
            valid = True
        elif kind == "url":
            valid = isinstance(value, dict) and set(value) == {"text", "link"} and all(isinstance(v, str) for v in value.values())
            valid = valid and value["link"].startswith(("https://", "http://"))
        if not valid:
            raise ValueError("Invalid value for table field " + name + " (" + kind + ").")


def same_values(expected, actual, fields):
    """Compare documented write/read representations without changing meaning."""
    for field in fields:
        name, kind = field["name"], field["type"]
        wanted, found = expected[name], actual.get(name)
        if wanted is None and found in (None, "", []):
            continue
        if wanted is None or found is None:
            return False
        try:
            if kind in {"number", "currency"}:
                equal = Decimal(str(wanted)) == Decimal(str(found))
            elif kind == "date":
                equal = timestamp(wanted) == timestamp(found)
            elif kind == "singleSelect":
                equal = wanted == found["name"]
            elif kind == "multipleSelect":
                equal = sorted(wanted) == sorted(item["name"] for item in found)
            else:
                equal = wanted == found
        except (ValueError, TypeError, KeyError, ArithmeticError):
            return False
        if not equal:
            return False
    return True


class DingTalkTables:
    def __init__(self, auth, operator_staff_id, *, opener=urlopen):
        self.auth, self.operator_staff_id = auth, operator_staff_id
        self.opener = opener
        self._operator = None

    def operator(self):
        if self._operator is None:
            value = self.auth._request_json(
                "https://oapi.dingtalk.com/topapi/v2/user/get?" + urlencode({"access_token": self.auth._access_token()}),
                method="POST", body={"userid": self.operator_staff_id})
            if value.get("errcode") not in (0, "0"):
                raise TableApiError("operator_lookup_failed_" + str(value.get("errcode")))
            self._operator = value.get("result", {}).get("unionid")
            if not self._operator:
                raise TableApiError("operator_union_id_missing")
        return self._operator

    def request(self, method, path, *, body=None, query=None):
        params = {"operatorId": self.operator(), **(query or {})}
        request = Request("https://api.dingtalk.com" + path + "?" + urlencode(params),
            data=json.dumps(body, ensure_ascii=False, allow_nan=False).encode() if body is not None else None,
            headers={"x-acs-dingtalk-access-token": self.auth._access_token(), "Content-Type": "application/json"}, method=method)
        try:
            with self.opener(request, timeout=30) as response:
                value = json.loads(response.read())
        except HTTPError as error:
            try:
                code = json.loads(error.read()).get("code", "http_" + str(error.code))
            except (ValueError, AttributeError):
                code = "http_" + str(error.code)
            # Never expose upstream messages, URLs, tokens or row values in logs.
            retryable = error.code == 429 or error.code >= 500 or code == "invalidRequest.document.stillInitializing"
            raise TableApiError(str(code), retryable=retryable) from None
        except (URLError, TimeoutError, OSError):
            raise TableApiError("transport_unconfirmed", retryable=True) from None
        except ValueError:
            raise TableApiError("invalid_response", retryable=True) from None
        if not isinstance(value, dict):
            raise TableApiError("invalid_response")
        return value

    @staticmethod
    def sheet_path(base, sheet=None):
        path = "/v1.0/notable/bases/" + quote(base, safe="") + "/sheets"
        return path if sheet is None else path + "/" + quote(sheet, safe="")

    def sheets(self, base):
        return self.request("GET", self.sheet_path(base))["value"]

    def fields(self, base, sheet):
        return self.request("GET", self.sheet_path(base, sheet) + "/fields")["value"]

    def create_sheet(self, base, name, fields):
        return self.request("POST", self.sheet_path(base), body={"name": name, "fields": fields})

    def create_field(self, base, sheet, field):
        return self.request("POST", self.sheet_path(base, sheet) + "/fields", body=field)

    def records(self, base, sheet, key, ids):
        if not ids:
            return []
        body = {"maxResults": 100, "filter": {"combination": "or", "conditions": [
            {"field": key, "operator": "equal", "value": [value]} for value in ids]}}
        records, seen = [], set()
        while True:
            page = self.request("POST", self.sheet_path(base, sheet) + "/records/list", body=body)
            records.extend(page["records"])
            if not page["hasMore"]:
                return records
            token = page.get("nextToken")
            if not token or token in seen:
                raise TableApiError("invalid_record_pagination")
            seen.add(token)
            body["nextToken"] = token

    def insert(self, base, sheet, records, client_token):
        return self.request("POST", self.sheet_path(base, sheet) + "/records",
            body={"records": [{"fields": record} for record in records]}, query={"clientToken": client_token})["value"]

    def children(self, parent):
        query = {"parentNodeId": parent, "maxResults": 50}
        records, seen = [], set()
        while True:
            page = self.request("GET", "/v2.0/wiki/nodes", query=query)
            records.extend(page["nodes"])
            token = page.get("nextToken")
            if not token:
                return records
            if token in seen:
                raise TableApiError("invalid_node_pagination")
            seen.add(token)
            query["nextToken"] = token

    def create_month(self, workspace, parent, title):
        # BASE is documented in the AI Table data-structure reference. App-token
        # creation still requires live verification before enabling a target.
        return self.request("POST", "/v1.0/doc/workspaces/" + quote(workspace, safe="") + "/docs",
            body={"name": title, "docType": "BASE", "operatorId": self.operator(), "parentNodeId": parent})
