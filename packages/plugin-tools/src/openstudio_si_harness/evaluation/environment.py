"""Networking settings needed by hosted agents and judges on lab networks."""

NETWORK_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)

BEDROCK_KEY = "AWS_BEARER_TOKEN_BEDROCK"


def agent_key_name(config):
    agent = config["agent"]
    if agent.get("provider") == "bedrock":
        default = BEDROCK_KEY
    elif config["host"] == "claude":
        default = "ANTHROPIC_API_KEY"
    else:
        default = "OPENAI_API_KEY"
    return agent.get("api_key_env", default)
