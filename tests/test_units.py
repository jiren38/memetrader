import asyncio
import base64

import pytest

from memetrader.core import curve
from memetrader.safety import SafetyViolation, assert_paper_only
from memetrader.sources import pump_decoder as pd
from memetrader.util import ws
from memetrader.util.b58 import b58decode, b58encode


# ---------------- WebSocket (vettori RFC 6455) ----------------
def test_ws_accept_key_rfc_vector():
    assert ws.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_ws_masked_frame_rfc_vector():
    f = ws.encode_frame(0x1, b"Hello", mask=True, mask_key=bytes.fromhex("37fa213d"))
    assert f == bytes.fromhex("818537fa213d7f9f4d5158")


def test_ws_read_unmasked_and_long_frames():
    async def go():
        r = asyncio.StreamReader()
        r.feed_data(bytes.fromhex("810548656c6c6f"))
        big = b"x" * 70000
        r.feed_data(ws.encode_frame(0x2, big, mask=False))
        r.feed_eof()
        a = await ws.read_frame(r)
        b = await ws.read_frame(r)
        return a, b
    a, b = asyncio.run(go())
    assert a == (True, 1, b"Hello")
    assert b[1] == 2 and len(b[2]) == 70000


# ---------------- base58 ----------------
def test_b58_roundtrip_known():
    pk = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
    raw = b58decode(pk)
    assert len(raw) == 32 and b58encode(raw) == pk
    assert b58encode(b"\0" * 32) == "1" * 32


# ---------------- curva ----------------
def test_curve_initial_price_and_mcap():
    p = curve.price_sol(curve.INITIAL_VSOL, curve.INITIAL_VTOK)
    assert abs(p - 30 / 1_073_000_000) < 1e-15
    assert abs(curve.mcap_sol(curve.INITIAL_VSOL, curve.INITIAL_VTOK) - 27.96) < 0.01


def test_curve_roundtrip_costs_fees():
    v, t, rs, rt = curve.INITIAL_VSOL * 2, curve.INITIAL_VTOK // 2, 30 * curve.LAMPORTS, curve.INITIAL_RTOK // 2
    out, avg, imp = curve.quote_buy(v, t, rt, 0.5, 1.25)
    assert out > 0 and imp > 1.25  # fee + impatto
    v2, t2, rs2, rt2, out2 = curve.apply_buy(v, t, rs, rt, int(0.5 * curve.LAMPORTS / 1.0125))
    assert out2 == out
    back, _, _ = curve.quote_sell(v2, t2, rs2, out, 1.25)
    loss = (1 - back / 0.5) * 100
    assert 2.4 < loss < 2.6   # circa 2 x 1.25% di fee, impatto annullato in andata e ritorno


def test_curve_sell_cannot_exceed_real_sol():
    net, _, _ = curve.quote_sell(curve.INITIAL_VSOL, curve.INITIAL_VTOK, 1 * curve.LAMPORTS,
                                 100_000_000 * curve.TOKEN_UNIT, 1.25)
    assert net <= 1.0


def test_graduation_near_85_sol():
    v, t, rs, rt = curve.INITIAL_VSOL, curve.INITIAL_VTOK, 0, curve.INITIAL_RTOK
    # quanti SOL servono per esaurire i token reali: k/(vtok-rtok) - vsol
    need = (v * t) / (t - rt) - v
    assert 84 < need / curve.LAMPORTS < 86


# ---------------- decoder eventi pump.fun ----------------
def test_discriminators_match_known_pump_values():
    assert list(pd.TRADE_DISC) == [189, 219, 127, 211, 78, 230, 97, 238]
    assert base64.b64encode(pd.TRADE_DISC).decode().startswith("vdt/007m")  # prefisso noto dei log reali
    assert list(pd.CREATE_DISC) == [27, 114, 169, 77, 222, 235, 99, 118]


def test_decode_trade_and_create_roundtrip():
    mint, user, creator = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P", "11111111111111111111111111111111", \
        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
    raw = pd.encode_trade(mint, 123, 456, True, user, 1700000000, 31, 32, 33, 34, creator=creator)
    logs = ["Program log: Instruction: Buy", "Program data: " + base64.b64encode(raw).decode(),
            "Program data: " + base64.b64encode(b"\x00" * 40).decode()]
    ev = pd.parse_logs(logs)
    assert len(ev) == 1 and ev[0][0] == "trade"
    d = ev[0][1]
    assert d["mint"] == mint and d["user"] == user and d["is_buy"] and d["sol_amount"] == 123
    assert (d["vsol"], d["vtok"], d["rsol"], d["rtok"]) == (31, 32, 33, 34) and d["creator"] == creator
    raw = pd.encode_create("Dog", "DOG", "https://x/y.json", mint, user, creator, 1700000000,
                           curve.INITIAL_VTOK, curve.INITIAL_VSOL)
    (k, c), = pd.parse_logs(["Program data: " + base64.b64encode(raw).decode()])
    assert k == "create" and c["symbol"] == "DOG" and c["mint"] == mint and c["vsol"] == curve.INITIAL_VSOL


def test_decoder_ignores_garbage():
    assert pd.parse_logs(["Program data: !!!notbase64", "Program data: " + base64.b64encode(pd.TRADE_DISC + b"x").decode()]) == []


# ---------------- sicurezza ----------------
def test_safety_rejects_wallet_secrets():
    with pytest.raises(SafetyViolation):
        assert_paper_only({"sources": {"private_key": "abc"}})
    with pytest.raises(SafetyViolation):
        assert_paper_only({"x": [{"seed_phrase": "a b c"}]})
    assert_paper_only({"risk": {"initial_capital_usd": 1000}})


def test_no_signing_code_in_project():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1] / "memetrader"
    src = "\n".join(p.read_text(encoding="utf-8") for p in root.rglob("*.py"))
    for forbidden in ("sendTransaction", "signTransaction", "Keypair", "nacl", "ed25519", "trade-local",
                      "solders", "solana.rpc"):
        assert forbidden not in src, forbidden
