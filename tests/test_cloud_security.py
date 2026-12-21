"""签名、鉴权与注册接口测试。"""

from __future__ import annotations

import base64

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA


def _register(client, corp_id="corp-test", secret="secret-test", client_id="box-001"):
    resp = client.post(
        "/register",
        json={"corp_id": corp_id, "secret": secret, "client_id": client_id},
        headers={"X-Register-Token": "test-register-token"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_register_and_signed_request(cloud_client):
    data = _register(cloud_client)
    assert data["client_id"] == "box-001"
    assert data["auth_key"]

    from app.security import sign_request
    import time

    ts = int(time.time())
    path = "/api/clients"
    sig = sign_request(data["auth_key"], "GET", path, "", ts)
    resp = cloud_client.get(path, headers={
        "X-Client-Id": "box-001", "X-Timestamp": str(ts), "X-Signature": sig,
    })
    assert resp.status_code == 200
    assert resp.json()[0]["client_id"] == "box-001"


def test_register_requires_token(cloud_client):
    resp = cloud_client.post("/register", json={"corp_id": "c", "secret": "s"})
    assert resp.status_code == 403


def test_register_same_corp_returns_same_credentials(cloud_client):
    first = _register(cloud_client, client_id="box-a")
    second = _register(cloud_client, client_id="box-a")
    assert first["auth_key"] == second["auth_key"]
    # 同一 corp 换 client_id：凭据迁移到新 ID
    third = _register(cloud_client, client_id="box-b")
    assert third["client_id"] == "box-b"
    assert third["auth_key"] == first["auth_key"]
    # 旧 ID 已失效
    from app.security import sign_request
    import time

    ts = int(time.time())
    sig = sign_request(first["auth_key"], "GET", "/api/clients", "", ts)
    resp = cloud_client.get("/api/clients", headers={
        "X-Client-Id": "box-a", "X-Timestamp": str(ts), "X-Signature": sig,
    })
    assert resp.status_code in (401, 404)


def test_wrong_secret_rejected_on_reregister(cloud_client):
    _register(cloud_client, secret="right")
    resp = cloud_client.post(
        "/register",
        json={"corp_id": "corp-test", "secret": "wrong", "client_id": "box-001"},
        headers={"X-Register-Token": "test-register-token"},
    )
    assert resp.status_code == 403


def test_bad_signature_and_expired_timestamp(cloud_client):
    data = _register(cloud_client)
    from app.security import sign_request
    import time

    ts = int(time.time()) - 1000
    sig = sign_request(data["auth_key"], "GET", "/api/clients", "", ts)
    resp = cloud_client.get("/api/clients", headers={
        "X-Client-Id": "box-001", "X-Timestamp": str(ts), "X-Signature": sig,
    })
    assert resp.status_code == 401
    resp = cloud_client.get("/api/clients", headers={
        "X-Client-Id": "box-001", "X-Timestamp": str(int(time.time())), "X-Signature": "bad",
    })
    assert resp.status_code == 401


def test_ws_auth_verify():
    from app.security import hmac_sha256_hex, verify_ws_auth

    now = 1_700_000_000
    sig = hmac_sha256_hex("key", f"client1{now}")
    assert verify_ws_auth("key", "client1", now, sig, now=now)
    assert not verify_ws_auth("key", "client1", now, sig, now=now + 1000)
    assert not verify_ws_auth("key", "client2", now, sig, now=now)


def test_rsa_decrypt_roundtrip(tmp_path):
    from app.pull_worker import decrypt_random_key

    key = RSA.generate(2048)
    pem = tmp_path / "private.pem"
    pem.write_bytes(key.export_key())
    raw_key = b"0123456789abcdef"  # 16 字节 AES key
    encrypted = PKCS1_v1_5.new(key.publickey()).encrypt(raw_key)
    assert decrypt_random_key(base64.b64encode(encrypted).decode(), str(pem)) == raw_key
