"""Tests fuer die Geheimnis-Pruefung (``nexus/secret_gate.py``).

Alle Beispielwerte sind erfunden und offensichtlich synthetisch. Geprueft
werden: jedes Muster mit Positiv- und Negativfall, Idempotenz, dass der
geheime Wert weder im Text noch in der Warnung stehen bleibt, und der
Einbau in ``write_gate.prepare``.
"""

from __future__ import annotations

import pytest

from nexus.secret_gate import redact_secrets
from nexus.write_gate import last_reason, prepare

# ── Erfundene Beispielwerte ───────────────────────────────────────────

FAKE_AWS_ACCESS = "AKIAFAKE1234FAKE1234"
FAKE_AWS_SECRET = "FakeAwsSecretValue1234567890"
FAKE_GHP = "ghp_FakeTokenFakeTokenFakeTokenFakeToken"
FAKE_PAT = "github_pat_FakeToken_FakeToken_FakeToken_1234"
FAKE_SLACK_XOX = "xoxb-123456789012-123456789012-FakeToken"
FAKE_SLACK_XAPP = "xapp-1-A1234567890-1234567890123-abcdef123456"
FAKE_OPENAI = "sk-FakeKey1234567890abcdef"
FAKE_TELEGRAM = "123456789:" + ("A" * 11) + ("b" * 11) + ("1" * 10) + "_-" + "Z"
FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.FakeSignature1234567890"
FAKE_PEM_BODY = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5ejAxMjM0NTY3ODk="
FAKE_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    + FAKE_PEM_BODY
    + "\n-----END RSA PRIVATE KEY-----"
)


# ── Einzelmuster: Positivfaelle ───────────────────────────────────────


class TestMusterPositiv:
    def test_pem_block_mehrzeilig(self):
        text = f"Schluessel liegt hier:\n{FAKE_PEM}\nEnde der Nachricht."
        cleaned, warnings = redact_secrets(text)
        assert "[REDACTED:pem_private_key]" in cleaned
        assert "BEGIN RSA PRIVATE KEY" not in cleaned
        assert FAKE_PEM_BODY not in cleaned
        assert "Ende der Nachricht." in cleaned
        assert any("pem_private_key" in w for w in warnings)
        assert FAKE_PEM_BODY not in " ".join(warnings)

    def test_pem_ohne_end_zeichen_wird_bis_textende_geschwaerzt(self):
        text = f"Anfang\n-----BEGIN PRIVATE KEY-----\n{FAKE_PEM_BODY}\nRest ohne Ende"
        cleaned, warnings = redact_secrets(text)
        assert "[REDACTED:pem_private_key]" in cleaned
        assert FAKE_PEM_BODY not in cleaned
        assert "Anfang" in cleaned
        assert any("pem_private_key" in w for w in warnings)

    @pytest.mark.parametrize("prefix", ["AKIA", "ASIA", "ABIA", "ACCA"])
    def test_aws_access_key_praefixe(self, prefix):
        value = prefix + "FAKE1234FAKE1234"
        cleaned, warnings = redact_secrets(f"Kennung {value} im Text")
        assert value not in cleaned
        assert "[REDACTED:aws_access_key]" in cleaned
        assert any("aws_access_key" in w for w in warnings)

    @pytest.mark.parametrize("text,value", [
        (f"aws_secret_access_key = {FAKE_AWS_SECRET}", FAKE_AWS_SECRET),
        (f"AWS_SECRET={FAKE_AWS_SECRET}", FAKE_AWS_SECRET),
        (f'aws_secret: "{FAKE_AWS_SECRET}"', FAKE_AWS_SECRET),
    ])
    def test_aws_secret_im_kontext(self, text, value):
        cleaned, warnings = redact_secrets(text)
        assert value not in cleaned
        assert "[REDACTED:aws_secret]" in cleaned
        assert any("aws_secret" in w for w in warnings)

    @pytest.mark.parametrize("value", [FAKE_GHP, FAKE_PAT])
    def test_github_token(self, value):
        cleaned, warnings = redact_secrets(f"Token {value} gefunden")
        assert value not in cleaned
        assert "[REDACTED:github_token]" in cleaned
        assert any("github_token" in w for w in warnings)

    @pytest.mark.parametrize("value", [FAKE_SLACK_XOX, FAKE_SLACK_XAPP])
    def test_slack_token(self, value):
        cleaned, warnings = redact_secrets(f"Slack {value} im Protokoll")
        assert value not in cleaned
        assert "[REDACTED:slack_token]" in cleaned
        assert any("slack_token" in w for w in warnings)

    def test_openai_key(self):
        cleaned, warnings = redact_secrets(f"Modell mit {FAKE_OPENAI} aufrufen")
        assert FAKE_OPENAI not in cleaned
        assert "[REDACTED:openai_key]" in cleaned
        assert any("openai_key" in w for w in warnings)

    def test_telegram_bot_token(self):
        cleaned, warnings = redact_secrets(f"Bot {FAKE_TELEGRAM} gestartet")
        assert FAKE_TELEGRAM not in cleaned
        assert "[REDACTED:telegram_bot_token]" in cleaned
        assert any("telegram_bot_token" in w for w in warnings)

    def test_jwt(self):
        cleaned, warnings = redact_secrets(f"Bearer-Antwort {FAKE_JWT} erhalten")
        assert FAKE_JWT not in cleaned
        assert "[REDACTED:jwt]" in cleaned
        assert any("jwt" in w for w in warnings)

    def test_authorization_header_ganze_zeile(self):
        text = "Request:\nAuthorization: Bearer FakeHeaderValue1234567890\nEnde"
        cleaned, warnings = redact_secrets(text)
        assert "FakeHeaderValue1234567890" not in cleaned
        assert "Authorization: [REDACTED:authorization]" in cleaned
        assert cleaned.startswith("Request:\n")
        assert cleaned.endswith("\nEnde")
        assert any("authorization" in w for w in warnings)

    def test_authorization_basic_header(self):
        text = "authorization: Basic dGVzdDp0ZXN0MTIzNDU="
        cleaned, warnings = redact_secrets(text)
        assert "dGVzdDp0ZXN0MTIzNDU=" not in cleaned
        assert "[REDACTED:authorization]" in cleaned
        assert any("authorization" in w for w in warnings)

    def test_bare_bearer(self):
        cleaned, warnings = redact_secrets("Zeile: Bearer FakeToken1234567890 Ende")
        assert "FakeToken1234567890" not in cleaned
        assert "[REDACTED:bearer_token]" in cleaned
        assert any("bearer_token" in w for w in warnings)

    def test_bare_basic(self):
        cleaned, warnings = redact_secrets("Zeile: Basic dGVzdDp0ZXN0MTIzNDU= Ende")
        assert "dGVzdDp0ZXN0MTIzNDU=" not in cleaned
        assert "[REDACTED:basic_auth]" in cleaned
        assert any("basic_auth" in w for w in warnings)

    def test_kurzer_bearer_mit_ziffern_wird_ersetzt(self):
        cleaned, warnings = redact_secrets("Zeile: Bearer abc123 Ende")
        assert "abc123" not in cleaned
        assert "[REDACTED:bearer_token]" in cleaned
        assert any("bearer_token" in w for w in warnings)

    @pytest.mark.parametrize("text,value", [
        ("api_key = FakeApiKey1234567890", "FakeApiKey1234567890"),
        (f"API_KEY={FAKE_AWS_SECRET}", FAKE_AWS_SECRET),
        ("client_secret: FakeSecretValue123456", "FakeSecretValue123456"),
        ("access_token=FakeAccessToken123456", "FakeAccessToken123456"),
        ("password = FakePasswordValue123456", "FakePasswordValue123456"),
        ('password = "Fake Password Value 123456"', "Fake Password Value 123456"),
        ("passwort=FakePasswort123456", "FakePasswort123456"),
        ("X-API-Key: FakeXApiKeyValue123456", "FakeXApiKeyValue123456"),
        ('{"api_key": "FakeJsonApiKey123456"}', "FakeJsonApiKey123456"),
        ("'client_secret': 'FakeJsonSecret123456'", "FakeJsonSecret123456"),
    ])
    def test_generische_schluessel_wert_zuordnung(self, text, value):
        cleaned, warnings = redact_secrets(text)
        assert value not in cleaned
        assert "[REDACTED:generic_secret]" in cleaned
        assert any("generic_secret" in w for w in warnings)

    def test_gross_kleinschreibung(self):
        cleaned, warnings = redact_secrets("PASSWORD=FakePasswordValue123456")
        assert "FakePasswordValue123456" not in cleaned
        assert "[REDACTED:generic_secret]" in cleaned
        assert warnings


# ── Einzelmuster: Negativfaelle ───────────────────────────────────────


class TestMusterNegativ:
    @pytest.mark.parametrize("text", [
        "Die Sitzung hat die Kennung 550e8400-e29b-41d4-a716-446655440000.",
        "Der SHA256-Abdruck ist a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef.",
        "Bestellnummer: 1234567890123456",
        "Telefon: +49 30 123456789",
        "Der Secretary hat das Passwort fuer den Zugang notiert.",
        "Die normale Prosa enthaelt weder Schluessel noch Zugangsdaten.",
        "password=short123",
        "api_key=abc123",
        "secret: kurz",
        "secretary: thisisaverylongharmlessword",
        "tokenizer_configuration=thisisaverylongharmlessvalue",
        "Der Token ist ein Wort in einem normalen Satz.",
        "Bearer authentication is required",
        "Basic authentication is required",
        "ghp_short",
        "sk-kurz",
        "AKIA123",
        "xoxb-kurz",
        "123456789:short",
        "eyJzu-kurz",
        "a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef",
    ])
    def test_harmloser_text_bleibt_unveraendert(self, text):
        cleaned, warnings = redact_secrets(text)
        assert cleaned == text
        assert warnings == []

    def test_kurzer_wert_unter_grenze_bleibt(self):
        # 15 Zeichen: noch unter der Grenze von 16.
        text = "password = " + "A" * 15
        cleaned, warnings = redact_secrets(text)
        assert cleaned == text
        assert warnings == []

    def test_wert_ab_grenze_wird_ersetzt(self):
        text = "password = " + "A" * 16
        cleaned, warnings = redact_secrets(text)
        assert cleaned == "password = [REDACTED:generic_secret]"
        assert warnings == ["redacted generic_secret (1)"]


# ── Idempotenz und Warnungsinhalt ─────────────────────────────────────


class TestIdempotenz:
    def test_zweiter_lauf_aendert_nichts_und_warnt_nicht(self):
        text = (
            f"Der Zugang api_key={FAKE_AWS_SECRET} und das Token {FAKE_GHP} "
            f"sowie {FAKE_PEM}"
        )
        once, first_warnings = redact_secrets(text)
        twice, second_warnings = redact_secrets(once)
        assert twice == once
        assert second_warnings == []
        assert first_warnings
        assert once.count("[REDACTED:generic_secret]") == 1
        assert once.count("[REDACTED:github_token]") == 1
        assert once.count("[REDACTED:pem_private_key]") == 1
        assert "[REDACTED:[REDACTED:" not in once

    def test_warnung_nennt_nur_typ_und_anzahl(self):
        text = f"api_key={FAKE_AWS_SECRET} und password=FakePasswordValue123456"
        cleaned, warnings = redact_secrets(text)
        assert cleaned.count("[REDACTED:generic_secret]") == 2
        assert warnings == ["redacted generic_secret (2)"]
        joined = " ".join(warnings)
        assert FAKE_AWS_SECRET not in joined
        assert "FakePasswordValue123456" not in joined

    def test_zahlwort_wird_nicht_mitgezaehlt_bei_wiederholung(self):
        text = f"Bearer FakeToken1234567890"
        once, warnings1 = redact_secrets(text)
        twice, warnings2 = redact_secrets(once)
        assert once == "Bearer [REDACTED:bearer_token]"
        assert twice == once
        assert warnings1
        assert warnings2 == []

    @pytest.mark.parametrize("text", [
        f"Schluessel:\n{FAKE_PEM}\nEnde",
        f"Authorization: Bearer FakeHeaderValue1234567890\nEnde",
        "authorization: Basic dGVzdDp0ZXN0MTIzNDU=",
        "Bearer FakeToken1234567890",
        "Basic dGVzdDp0ZXN0MTIzNDU=",
        f"aws_secret_access_key = {FAKE_AWS_SECRET}",
        f'api_key = "{FAKE_AWS_SECRET}"',
        f"api_key={FAKE_AWS_SECRET}",
        f"password = 'Fake Password Value 123456'",
        f"Token {FAKE_GHP}",
        f"Modell {FAKE_OPENAI}",
    ])
    def test_alle_muster_sind_idempotent(self, text):
        once, warnings1 = redact_secrets(text)
        twice, warnings2 = redact_secrets(once)
        assert warnings1
        assert twice == once
        assert warnings2 == []


# ── Einbau in write_gate.prepare ──────────────────────────────────────


class TestWriteGateIntegration:
    def test_prepare_bereinigt_und_meldet_warnung(self):
        text = f"Der Zugang lautet api_key={FAKE_AWS_SECRET} und ist nur fuer Tests."
        prepared = prepare(text, category="fact")
        assert prepared is not None, last_reason()
        assert FAKE_AWS_SECRET not in prepared["content"]
        assert "[REDACTED:generic_secret]" in prepared["content"]
        assert prepared["secret_warnings"] == ["redacted generic_secret (1)"]
        assert FAKE_AWS_SECRET not in str(prepared["secret_warnings"])

    def test_prepare_bereinigt_mehrere_muster_vor_der_pruefung(self):
        text = (
            f"Die Meldung enthaelt {FAKE_GHP} und {FAKE_PEM} "
            f"sowie password=FakePasswordValue123456 im Satz."
        )
        prepared = prepare(text, category="session")
        assert prepared is not None, last_reason()
        content = prepared["content"]
        for secret in (FAKE_GHP, FAKE_PEM_BODY, "FakePasswordValue123456"):
            assert secret not in content
        assert "[REDACTED:github_token]" in content
        assert "[REDACTED:pem_private_key]" in content
        assert "[REDACTED:generic_secret]" in content
        warnings = prepared["secret_warnings"]
        assert any("github_token" in w for w in warnings)
        assert any("pem_private_key" in w for w in warnings)
        assert any("generic_secret" in w for w in warnings)
        joined = " ".join(warnings)
        for secret in (FAKE_GHP, FAKE_PEM_BODY, "FakePasswordValue123456"):
            assert secret not in joined

    def test_prepare_ohne_geheimnis_hat_kein_warnungsfeld(self):
        prepared = prepare("Der Verteiler steht im Flur neben der Kellertuer.", category="fact")
        assert prepared is not None, last_reason()
        assert "secret_warnings" not in prepared

    def test_prepare_zweiter_lauf_ist_idempotent(self):
        text = f"Der Zugang lautet api_key={FAKE_AWS_SECRET} und ist nur fuer Tests."
        first = prepare(text, category="fact")
        assert first is not None, last_reason()
        second = prepare(first["content"], category="fact")
        assert second is not None, last_reason()
        assert second["content"] == first["content"]
        assert "secret_warnings" not in second

    def test_prepare_weist_geheimnis_nicht_ab(self):
        # Ein Satz mit Zugangsdaten bleibt ein gueltiger Fakt; nur der Wert
        # wird ersetzt, der Eintrag selbst wird nicht abgelehnt.
        text = f"Die Verbindung nutzt den Schluessel {FAKE_AWS_ACCESS} fuer den Test."
        prepared = prepare(text, category="fact")
        assert prepared is not None, last_reason()
        assert prepared["content"] == (
            "Die Verbindung nutzt den Schluessel [REDACTED:aws_access_key] fuer den Test."
        )
        assert prepared["secret_warnings"] == ["redacted aws_access_key (1)"]
