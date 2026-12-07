"""Local resolver fixture for Docs release and containment tests."""


def install_dns_fixture(directory):
    (directory / "sitecustomize.py").write_text('''import os
import socket

real_getaddrinfo = socket.getaddrinfo

def getaddrinfo(host, port, *args, **kwargs):
    if host != "docs.iyi.dev":
        return real_getaddrinfo(host, port, *args, **kwargs)
    mode = os.environ.get("IYI_TEST_DNS_MODE", "present")
    if mode == "nxdomain":
        raise socket.gaierror(socket.EAI_NONAME, "not found")
    if mode == "error":
        raise socket.gaierror(socket.EAI_AGAIN, "temporary DNS failure")
    if mode == "ipv6":
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2600:1901:0:53::", port, 0, 0))]
    if mode == "empty":
        return []
    if mode != "present":
        raise RuntimeError("unknown test DNS mode")
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("199.36.158.100", port))]

socket.getaddrinfo = getaddrinfo
''', encoding="utf-8")
    return {"PYTHONPATH": str(directory), "IYI_TEST_DNS_MODE": "present"}
