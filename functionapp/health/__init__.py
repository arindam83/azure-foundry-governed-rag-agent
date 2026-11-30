"""HTTP deployment health check for the hosted tool Function App."""

import azure.functions as func


def main(req: func.HttpRequest) -> func.HttpResponse:
    """Return a stable health response."""
    return func.HttpResponse("hosted-tool-worker healthy", status_code=200)
