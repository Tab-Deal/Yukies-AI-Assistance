import re
import pytest
from httpx import ASGITransport, AsyncClient

from backend.database import init_db
from backend.main import app
from backend.services.guardrails import analyze_customer_input, sanitize_ai_response


@pytest.fixture(autouse=True)
async def setup_database():
    await init_db()
    from backend.database import SessionLocal
    from backend.models import User, Conversation, Message, ConsentRecord, AuditLog
    with SessionLocal() as s:
        s.query(Message).delete()
        s.query(Conversation).delete()
        s.query(ConsentRecord).delete()
        s.query(AuditLog).delete()
        s.query(User).delete()
        s.commit()


@pytest.mark.asyncio
async def test_guardrails_zero_emoji_and_cosmetics_law():
    raw = (
        "Unsere Body Butter verhindert Schwangerschaftsstreifen 😊 und hält die Haut elastisch! "
        "Der Tummy Stick löst Krämpfe und Blähungen effektiv bei Drei-Monats-Koliken 🌿."
    )
    cleaned, fixes = sanitize_ai_response(raw)
    assert "😊" not in cleaned
    assert "🌿" not in cleaned
    assert "verhindert Schwangerschaftsstreifen" not in cleaned
    assert "pflegt die Haut, während sie sich dehnt" in cleaned
    assert "unterstützt die natürliche Elastizität der Haut" in cleaned
    assert "Drei-Monats-Koliken" not in cleaned
    assert len(fixes) >= 3


def test_pre_guardrail_offen_and_du_sie_detection():
    # Formal 'Sie' + [OFFEN] Body Butter frequency
    res_sie = analyze_customer_input(
        "Guten Tag, können Sie mir sagen, wie oft und wie viel Body Butter ich auftragen soll?"
    )
    assert res_sie.address_form == "Sie"
    assert res_sie.requires_immediate_handoff is True
    assert "[OFFEN]" in (res_sie.handoff_reason or "")

    # Broken Tummy Stick
    res_stick = analyze_customer_input("Der Stiel meines Tummy Sticks ist abgebrochen!")
    assert res_stick.requires_immediate_handoff is True
    assert res_stick.special_instruction == "tummy_stick_broken"


@pytest.mark.asyncio
async def test_guest_requires_gdpr_consent_and_creates_persistent_user_id():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Guest without consent must be rejected (Austrian DSG / GDPR)
        bad_res = await client.post(
            "/api/chat/session",
            json={
                "shopify_customer_id": None,
                "full_name": "Klara Gast",
                "email": "klara.gast@example.at",
                "gdpr_consent": False,
                "language": "de",
            },
        )
        assert bad_res.status_code == 400

        # 2. Guest with consent creates persistent user_id + optional newsletter opt-in
        ok_res = await client.post(
            "/api/chat/session",
            json={
                "shopify_customer_id": None,
                "full_name": "Klara Gast",
                "email": "klara.gast@example.at",
                "gdpr_consent": True,
                "newsletter_consent": True,
                "language": "de",
            },
        )
        assert ok_res.status_code == 200
        session_data = ok_res.json()
        assert session_data["user_id"]
        assert session_data["is_logged_in_shopify"] is False
        assert session_data["newsletter_consent"] is True

        # 3. Ask about Sugar Scrub turning brown
        msg_res = await client.post(
            "/api/chat/message",
            json={
                "user_id": session_data["user_id"],
                "conversation_id": session_data["conversation_id"],
                "message": "Warum ist mein Sugar Scrub braun geworden?",
                "language": "de",
            },
        )
        assert msg_res.status_code == 200
        reply = msg_res.json()["reply_message"]
        assert "Rosenblüten" in reply["content"]
        assert any(
            p["handle"] == "yukies-sugarscrub" for p in reply["referenced_products"]
        )


@pytest.mark.asyncio
async def test_logged_in_shopify_customer_and_order_tracking_security():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Logged-in customer Anna Müller (#1042)
        anna_session = (
            await client.post(
                "/api/chat/session",
                json={
                    "shopify_customer_id": "cust_yukies_anna_101",
                    "full_name": "Anna Müller",
                    "email": "anna.mueller@example.at",
                    "gdpr_consent": True,
                    "language": "de",
                },
            )
        ).json()
        assert anna_session["is_logged_in_shopify"] is True

        # Anna checks her own order #1042 -> Allowed
        ord_res = await client.post(
            "/api/chat/message",
            json={
                "user_id": anna_session["user_id"],
                "conversation_id": anna_session["conversation_id"],
                "message": "Wo ist meine Bestellung #1042?",
                "language": "de",
            },
        )
        assert ord_res.status_code == 200
        reply_text = ord_res.json()["reply_message"]["content"]
        assert "#1042" in reply_text or "AT-POST-994821042" in reply_text or "Versendet" in reply_text

        # Anna tries to check Sophie's order #1048 -> Blocked by DSGVO check
        unauth_res = await client.post(
            "/api/chat/message",
            json={
                "user_id": anna_session["user_id"],
                "conversation_id": anna_session["conversation_id"],
                "message": "Wo ist meine Bestellung #1048?",
                "language": "de",
            },
        )
        assert unauth_res.status_code == 200
        unauth_text = unauth_res.json()["reply_message"]["content"]
        assert "Datenschutz" in unauth_text or "E-Mail-Adresse" in unauth_text or "nicht" in unauth_text.lower()


@pytest.mark.asyncio
async def test_live_agent_takeover_and_gdpr_export_erase():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        sess = (
            await client.post(
                "/api/chat/session",
                json={
                    "shopify_customer_id": None,
                    "full_name": "Lisa Test",
                    "email": "lisa.test@example.at",
                    "gdpr_consent": True,
                    "language": "de",
                },
            )
        ).json()
        conv_id = sess["conversation_id"]
        user_id = sess["user_id"]

        # Trigger handover via broken Tummy Stick
        esc = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": user_id,
                    "conversation_id": conv_id,
                    "message": "Der Stiel meines Tummy Sticks ist abgebrochen.",
                    "language": "de",
                },
            )
        ).json()
        assert esc["handover_triggered"] is True
        assert esc["status"] == "waiting_for_agent"
        assert "office@bacciorganics.com" in esc["reply_message"]["content"]

        # Unauthenticated admin attempt must be rejected with 401
        unauth_admin = await client.get("/api/admin/conversations")
        assert unauth_admin.status_code == 401

        # Silvia Ragucci takes over the conversation live (with Basic Auth)
        admin_auth = ("yukies", "yukies-wien-2026")
        takeover = await client.post(
            f"/api/admin/conversations/{conv_id}/takeover",
            json={"agent_name": "Silvia Ragucci"},
            auth=admin_auth,
        )
        assert takeover.status_code == 200
        assert takeover.json()["status"] == "agent_active"

        # Silvia sends a live message
        agent_msg = await client.post(
            f"/api/admin/conversations/{conv_id}/message",
            json={
                "agent_name": "Silvia Ragucci",
                "content": "Hallo Lisa, hier ist Silvia. Wir senden dir sofort Ersatz zu.",
            },
            auth=admin_auth,
        )
        assert agent_msg.status_code == 200
        assert agent_msg.json()["message"]["sender_type"] == "human_agent"

        # GDPR Export (Art. 15)
        exp = await client.get(f"/api/admin/gdpr/export/{user_id}", auth=admin_auth)
        assert exp.status_code == 200
        assert exp.json()["user_profile"]["user_id"] == user_id

        # GDPR Erase (Art. 17)
        erased = await client.delete(f"/api/admin/gdpr/erase/{user_id}", auth=admin_auth)
        assert erased.status_code == 200
        assert erased.json()["erased"] is True


@pytest.mark.asyncio
async def test_multilingual_french_and_italian_support():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. French Customer (Claire Dupont)
        fr_sess = (
            await client.post(
                "/api/chat/session",
                json={
                    "shopify_customer_id": None,
                    "full_name": "Claire Dupont",
                    "email": "claire.dupont@example.fr",
                    "gdpr_consent": True,
                    "language": "fr",
                },
            )
        ).json()
        assert fr_sess["user_id"]
        assert fr_sess["conversation_id"]

        # French Inquiry: Pregnancy care (Body Butter)
        fr_msg = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": fr_sess["user_id"],
                    "conversation_id": fr_sess["conversation_id"],
                    "message": "Quels produits recommandez-vous pour la grossesse ?",
                    "language": "fr",
                },
            )
        ).json()
        assert fr_msg["status"] == "ai_active"
        fr_content = fr_msg["reply_message"]["content"]
        assert any(w in fr_content.lower() for w in ["grossesse", "body butter", "beurre", "peau"])
        assert any(p["handle"] == "yukies-body-butter" for p in fr_msg["reply_message"]["referenced_products"])
        # No emojis
        assert not re.search(r"[\U0001F600-\U0001F64F]", fr_content)

        # French Handover Trigger: Broken stick
        fr_esc = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": fr_sess["user_id"],
                    "conversation_id": fr_sess["conversation_id"],
                    "message": "Le stick de mon Tummy Stick est cassé.",
                    "language": "fr",
                },
            )
        ).json()
        assert fr_esc["handover_triggered"] is True
        assert "office@bacciorganics.com" in fr_esc["reply_message"]["content"]
        assert "désolés" in fr_esc["reply_message"]["content"].lower()

        # 2. Italian Customer (Giulia Bianchi)
        it_sess = (
            await client.post(
                "/api/chat/session",
                json={
                    "shopify_customer_id": None,
                    "full_name": "Giulia Bianchi",
                    "email": "giulia.bianchi@example.it",
                    "gdpr_consent": True,
                    "language": "it",
                },
            )
        ).json()
        assert it_sess["user_id"]
        assert it_sess["conversation_id"]

        # Italian Inquiry: Baby care from birth
        it_msg = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": it_sess["user_id"],
                    "conversation_id": it_sess["conversation_id"],
                    "message": "Quali prodotti per neonati consigliate fin dalla nascita?",
                    "language": "it",
                },
            )
        ).json()
        assert it_msg["status"] == "ai_active"
        it_content = it_msg["reply_message"]["content"]
        assert any(w in it_content.lower() for w in ["nascita", "baby", "olio", "pancino", "bambini"])
        assert any(p["handle"] in ["yukies-baby-oil", "yukies-tummy-stick", "yukies-mild-hair-body-wash-150ml"] for p in it_msg["reply_message"]["referenced_products"])

        # Italian Handover Trigger: Human request
        it_esc = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": it_sess["user_id"],
                    "conversation_id": it_sess["conversation_id"],
                    "message": "Vorrei parlare con una persona vera.",
                    "language": "it",
                },
            )
        ).json()
        assert it_esc["handover_triggered"] is True
        assert "office@bacciorganics.com" in it_esc["reply_message"]["content"]
        assert "trasmetto" in it_esc["reply_message"]["content"].lower()


@pytest.mark.asyncio
async def test_allergen_exact_response_silvia_rule():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        sess = (
            await client.post(
                "/api/chat/session",
                json={
                    "full_name": "Silvia Tester",
                    "email": "silvia.test@yukies.at",
                    "gdpr_consent": True,
                    "language": "de",
                },
            )
        ).json()

        # Exact question Silvia asked: "gibt es allergene ?"
        res = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": sess["user_id"],
                    "conversation_id": sess["conversation_id"],
                    "message": "gibt es allergene ?",
                    "language": "de",
                },
            )
        ).json()

        reply = res["reply_message"]["content"]
        # Verify Silvia's exact words are present:
        assert "Folgende Produkte enthalten weder Parfüm noch ätherische Öle und sind somit frei von Allergenen:" in reply
        assert "Tummy Stick, Babyöl Mandel-Kokos, Hair & Body Wash" in reply
        assert "Shea Coco Butter" in reply
        assert "Sugar Scrub" in reply
        assert "keine deklarationspflichtigen Allergene" in reply
        # Verify no evasive statement
        assert "keine spezifischen Aussagen" not in reply.lower()
        # Verify relevant product cards are returned
        handles = [p["handle"] for p in res["reply_message"]["referenced_products"]]
        assert "yukies-tummy-stick" in handles
        assert "yukies-baby-oil" in handles


@pytest.mark.asyncio
async def test_christmas_campaign_dec15_updates_and_persian_handoff():
    # 1. Verify Layer 3 sanitizer bans "rückfettend" and renames "Bald Mama Wellness Set"
    raw_dec15 = "Unser rückfettendes Waschgel passt super zum Bald Mama Wellness Set."
    cleaned_dec15, fixes = sanitize_ai_response(raw_dec15)
    assert "rückfettend" not in cleaned_dec15.lower()
    assert "mildes Waschgel ohne Duftstoffe" in cleaned_dec15
    assert "Bald Mama Wellness Set" not in cleaned_dec15
    assert "YUKIES Mama Wellness Set" in cleaned_dec15

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 2. Verify live catalog structure (11 items, exact handles & Christmas prices)
        prods_res = await client.get("/api/products")
        assert prods_res.status_code == 200
        prods = {p["handle"]: p for p in prods_res.json()}
        assert "yukies-bald-mama-wellness-set" in prods
        assert prods["yukies-bald-mama-wellness-set"]["title"] == "YUKIES Mama Wellness Set"
        assert "yukies-self-care-ritual-set" in prods
        assert "yukies-babyparty-set" in prods
        assert "yukies-baby-erste-pflege-set" in prods
        assert "geschenksbox" in prods

        sess = (
            await client.post(
                "/api/chat/session",
                json={
                    "full_name": "Reza Test",
                    "email": "reza@example.com",
                    "gdpr_consent": True,
                    "language": "de",
                },
            )
        ).json()

        # 3. Black Friday / Christmas inquiry -> Christmas campaign active until 24.12.2026
        xmas_res = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": sess["user_id"],
                    "conversation_id": sess["conversation_id"],
                    "message": "Habt ihr noch Black Friday oder Weihnachtsangebote?",
                    "language": "de",
                },
            )
        ).json()

        xmas_content = xmas_res["reply_message"]["content"]
        assert "Weihnachtsaktion" in xmas_content or "24" in xmas_content
        assert "15" in xmas_content and "5" in xmas_content
        assert "yukies.at/pages/christmas" in xmas_content or "christmas" in xmas_content.lower()
        assert xmas_res["handover_triggered"] is False

        # 4. Apple Pay inquiry -> must explicitly state Apple Pay is NOT available
        pay_res = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": sess["user_id"],
                    "conversation_id": sess["conversation_id"],
                    "message": "Kann ich bei euch mit Apple Pay bezahlen?",
                    "language": "de",
                },
            )
        ).json()
        pay_content = pay_res["reply_message"]["content"]
        assert "nicht" in pay_content.lower()
        assert "Google Pay" in pay_content or "PayPal" in pay_content

        # 5. Persian human handoff request
        persian_res = (
            await client.post(
                "/api/chat/message",
                json={
                    "user_id": sess["user_id"],
                    "conversation_id": sess["conversation_id"],
                    "message": "سلام من میخوام با پشتیبانی و یک انسان صحبت کنم",
                    "language": "de",
                },
            )
        ).json()

        assert persian_res["handover_triggered"] is True
        assert persian_res["status"] == "waiting_for_agent"
        assert "office@bacciorganics.com" in persian_res["reply_message"]["content"]


@pytest.mark.asyncio
async def test_idempotent_consent_and_frictionless_guest_session():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Frictionless guest session (no full_name needed, defaults to Gast)
        first = (
            await client.post(
                "/api/chat/session",
                json={
                    "gdpr_consent": True,
                    "language": "de",
                },
            )
        ).json()
        assert first["full_name"] == "Gast"
        assert "Hallo Gast" not in first["welcome_message"]
        assert first["welcome_message"].startswith("Hallo,")

        # 2. Resume the same session 4 more times -> must NOT duplicate ConsentRecord
        for _ in range(4):
            resumed = await client.post(
                "/api/chat/session",
                json={
                    "user_id": first["user_id"],
                    "conversation_id": first["conversation_id"],
                    "gdpr_consent": True,
                    "language": "de",
                },
            )
            assert resumed.status_code == 200

        # Check admin detail to confirm exactly 1 consent record
        admin_auth = ("yukies", "yukies-wien-2026")
        detail = (
            await client.get(
                f"/api/admin/conversations/{first['conversation_id']}",
                auth=admin_auth,
            )
        ).json()
        assert len(detail["user"]["consents"]) == 1
        assert detail["user"]["consents"][0]["auth_source"] == "guest_chat_start"
