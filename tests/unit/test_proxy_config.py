from aistudio_api.config import build_browser_proxy


def test_browser_proxy_decodes_percent_encoded_credentials():
    proxy = build_browser_proxy(
        "http://user%40tenant:p%40ss%3Aword@proxy.example:8080"
    )

    assert proxy == {
        "server": "http://proxy.example:8080",
        "username": "user@tenant",
        "password": "p@ss:word",
    }
