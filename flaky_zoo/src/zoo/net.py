"""Code that talks to the internet."""
import socket
import urllib.request


def fetch_status(url: str = "https://example.com") -> int:
    with urllib.request.urlopen(url, timeout=3) as resp:
        return resp.status


def resolve(host: str = "api.github.com") -> str:
    return socket.gethostbyname(host)
