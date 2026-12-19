import json
from datetime import datetime, timezone
from typing import List

from flask import Request as FlaskRequest
from flask import g, request
from flask.wrappers import Response as FlaskResponse
from requests import PreparedRequest, Response


def byte_decode(data: bytes) -> str:
    return data.decode("utf-8", "backslashreplace")


LOGGING_ENABLED = False

# The gift code routes get the code in the request body, and anyone who has a code can redeem it, so neither the body
# nor the query string of these requests is recorded. A redirect repeats the query string in its Location header and
# in its body, so for these requests the response is recorded with its status and headers, but without the body and
# without the Location header.
SECRET_REQUEST_PATHS = ("/webshop/gift_code/lookup", "/webshop/member/current/gift_code/redeem")
NOT_LOGGED = "<not logged>"
SECRET_RESPONSE_HEADERS = ("location", "content-location")


def has_secret_in_request(path: str) -> bool:
    """
    Whether the request is to one of the secret paths. Repeated and trailing slashes are ignored, because the router
    redirects such a request to the real path and the client then sends the same body there.
    """
    return "/" + "/".join(part for part in path.split("/") if part) in SECRET_REQUEST_PATHS


class TrafficLogger:
    LOG_LIMIT = 64 * 1024
    service_traffic: List[object]

    def __init__(self) -> None:
        self.create_time = datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z"
        self.service_traffic = list()

    def log_service_traffic(self, traffic: Response) -> None:
        req: PreparedRequest = traffic.request
        req_body = byte_decode(req.body) if isinstance(req.body, bytes) else req.body

        req_data = {"method": req.method, "url": req.url, "headers": dict(req.headers), "body": req_body}
        resp_data = {
            "status": traffic.status_code,
            "headers": dict(traffic.headers),
            "data": traffic.text if len(traffic.content) < self.LOG_LIMIT else "<content too large for logging>",
        }
        self.service_traffic.append(
            {"timeElapsed": traffic.elapsed.total_seconds(), "request": req_data, "response": resp_data}
        )

    def commit(self, session_request: FlaskRequest, session_response: FlaskResponse) -> None:
        method = session_request.method
        secret_request = has_secret_in_request(session_request.path)
        session_request_data = {
            "date": self.create_time,
            "method": method,
            "url": session_request.path,
            "headers": dict(session_request.headers),
            "query": NOT_LOGGED if secret_request else session_request.args,
        }
        response_headers = dict(session_response.headers)
        if secret_request:
            response_headers = {
                name: NOT_LOGGED if name.lower() in SECRET_RESPONSE_HEADERS else value
                for name, value in response_headers.items()
            }
        session_response_data = {
            "date": datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + "Z",
            "status": session_response.status_code,
            "headers": response_headers,
        }

        if method == "GET":
            if secret_request:
                data = NOT_LOGGED
            elif len(session_response.data) > self.LOG_LIMIT:
                data = "<content too large for logging>"
            # Webship images are unnecessary and large
            elif session_request.path.startswith("/webshop/image/"):
                data = "<skipping image content>"
            else:
                data = byte_decode(session_response.data)
            session_response_data["data"] = data

        if method != "GET":
            if secret_request:
                data = NOT_LOGGED
            elif (session_request.content_length or 0) > self.LOG_LIMIT:
                data = "<content too large for logging>"
            else:
                data = session_request.get_data(as_text=True)
            session_request_data["data"] = data

        traffic_data = {
            "ip": session_request.remote_addr,
            "host": session_request.host,
            "request": session_request_data,
            "service_traffic": self.service_traffic,
            "response": session_response_data,
        }
        with open(f"/work/logs/{self.create_time}_{session_request.remote_addr}_{method}.json", "w") as file:
            json.dump(traffic_data, file, ensure_ascii=False)


def traffic_logger_init() -> None:
    """Add TrafficLogger instance to global object."""

    if LOGGING_ENABLED:
        # Create traffic logger object.
        g.traffic_logger = TrafficLogger()


def log_traffic(traffic: Response) -> None:
    """Log traffic to global object."""

    if LOGGING_ENABLED:
        traffic_logger: TrafficLogger = g.traffic_logger
        traffic_logger.log_service_traffic(traffic)


def traffic_logger_commit(response: FlaskResponse) -> None:
    """Write TrafficLogger data."""

    if LOGGING_ENABLED:
        traffic_logger: TrafficLogger = g.traffic_logger
        traffic_logger.commit(request, response)
