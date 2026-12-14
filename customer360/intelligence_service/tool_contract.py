from .models import QueryRequest, CustomersGetRequest, CallsGetRequest, MemoryGetRequest, MemoryPutRequest

def build_tool_contract(catalog, *, default_page_size, max_page_size):
    tools = []
    for name, description, model in (
        ("catalog", "List available fields and types.", None),
        ("customers_get", "Read one record and its events. Provide exactly one ID per request.", CustomersGetRequest),
        ("calls_get", "Read one call by ID. Provide exactly one ID per request.", CallsGetRequest),
        ("query", "Filter, group and aggregate authorized rows.", QueryRequest),
        ("memory_get", "Read private memory.", MemoryGetRequest),
        ("memory_put", "Update private memory with revision checks.", MemoryPutRequest),
    ):
        schema = model.model_json_schema() if model else {"type":"object","properties":{},"additionalProperties":False}
        if name=="query":
            schema["properties"]["page_size"].update(maximum=max_page_size,default=default_page_size)
        tools.append({"name":"customer360_"+name, "description":description, "inputSchema":schema})
    return {"tools":tools}
