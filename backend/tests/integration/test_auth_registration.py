import asyncio
import os
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4
from unittest.mock import AsyncMock

from fakeredis.aioredis import FakeRedis

import bcrypt
import pytest
from psycopg.errors import UniqueViolation
from pydantic import ValidationError
from sqlalchemy import create_engine, delete, make_url, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.auth import consent, login, registration
from app.application.auth.registration_workflow import RegistrationContext, RegistrationWorkflow
from app.infrastructure.redis.registration_limits import RateLimit, RegistrationRateLimiter
from app.infrastructure.security.csrf import CsrfProtection, CsrfRejected
from app.models import AuditEvent, AuthRefreshToken, AuthSession, ConsentEvidence, EmailVerificationToken, PasswordRecoveryToken, PendingEmailChange, User
from app.schemas.auth import ConsentVersions, LoginInput, RegistrationInput


VERIFICATION_TTL = timedelta(minutes=30)
PASSWORD = "Test-password-123"
VERSIONS = ConsentVersions(
    terms_version="terms-test-v1", privacy_version="privacy-test-v1",
    health_data_version="health-data-test-v1",
)


@pytest.fixture
def database():
    url = make_url(os.environ["TEST_DATABASE_URL"])
    assert url.drivername == "postgresql+psycopg"
    assert url.database == "glucovida_test"

    engine = create_engine(url)
    async_engine = create_async_engine(url)
    sessions = async_sessionmaker(async_engine)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT current_database()")) == "glucovida_test"

        # Psycopg requires a selector event loop on Windows.
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            async def register(data):
                async with sessions() as session:
                    return await registration.register_user(
                        session, data, verification_ttl=VERIFICATION_TTL,
                        current_consent_versions=VERSIONS, environment="test",
                    )

            async def authorize(user_id, version):
                async with sessions() as session:
                    await consent.require_health_data_authorization(
                        session, user_id, required_version=version, environment="test"
                    )

            try:
                yield engine, lambda data: runner.run(register(data)), runner, authorize, sessions
            finally:
                runner.run(async_engine.dispose())
    finally:
        engine.dispose()


@pytest.fixture
def emails(database):
    engine, *_ = database
    addresses = [f"{uuid4()}@example.com" for _ in range(2)]
    with engine.connect() as connection:
        assert connection.scalar(select(User.id).where(User.email.in_(addresses))) is None
    try:
        yield addresses
    finally:
        with engine.begin() as connection:
            connection.execute(delete(AuditEvent).where(
                AuditEvent.user_id.in_(select(User.id).where(User.email.in_(addresses)))
            ))
            user_ids = connection.scalars(
                delete(User).where(User.email.in_(addresses)).returning(User.id)
            ).all()
        with engine.connect() as connection:
            assert connection.scalar(select(User.id).where(User.email.in_(addresses))) is None
            assert connection.scalar(
                select(EmailVerificationToken.id).where(
                    EmailVerificationToken.user_id.in_(user_ids)
                )
            ) is None


def registration_input(email, *, authorized=False, versions=VERSIONS):
    return RegistrationInput(
        names="  Ana  ",
        surnames="  Garcia  ",
        email=email,
        password=PASSWORD,
        consent={
            **versions.model_dump(), "terms_accepted": True, "privacy_acknowledged": True, "health_data_authorized": authorized
        },
    )


def test_register_persists_pending_user_and_hashed_verification_token(database, emails):
    engine, register, *_ = database
    result = register(registration_input(f"  {emails[0].upper()}  "))
    raw_token = result.verification_token.get_secret_value()

    with engine.connect() as connection:
        user = connection.execute(
            select(User.__table__).where(User.id == result.user_id)
        ).one()
        token = connection.execute(
            select(EmailVerificationToken.__table__).where(
                EmailVerificationToken.user_id == result.user_id
            )
        ).one()

        evidence = {
            row.document_kind: row
            for row in connection.execute(
                select(ConsentEvidence.__table__).where(ConsentEvidence.user_id == result.user_id)
            )
        }

    assert (evidence["terms"].document_version, evidence["terms"].accepted) == (
        VERSIONS.terms_version, True
    )
    assert (evidence["privacy"].document_version, evidence["privacy"].accepted) == (
        VERSIONS.privacy_version, True
    )
    assert (evidence["health_data"].document_version, evidence["health_data"].accepted) == (
        VERSIONS.health_data_version, False
    )
    assert all(row.document_status == "test" and row.recorded_at == token.issued_at
               and len(row.document_sha256) == 64 for row in evidence.values())
    assert user.id == result.user_id
    assert (user.names, user.surnames, user.email) == ("Ana", "Garcia", emails[0])
    assert user.account_status == "pending_verification"
    assert user.email_verified_at is None
    assert user.password_hash.split("$")[2] == "12"
    assert bcrypt.checkpw(PASSWORD.encode(), user.password_hash.encode())
    assert token.token_hash == sha256(raw_token.encode("ascii")).digest()
    assert token.expires_at - token.issued_at == VERIFICATION_TTL
    assert token.consumed_at is None
    assert token.revoked_at is None
    assert result.model_dump() == {"user_id": result.user_id}


def test_duplicate_normalized_email_preserves_existing_registration(database, emails):
    engine, register, *_ = database
    result = register(registration_input(emails[0]))

    with pytest.raises(registration.DuplicateEmailError):
        register(registration_input(emails[0].upper()))

    with engine.connect() as connection:
        assert connection.scalars(
            select(User.id).where(User.email == emails[0])
        ).all() == [result.user_id]
        token_hashes = connection.scalars(
            select(EmailVerificationToken.token_hash).where(
                EmailVerificationToken.user_id == result.user_id
            )
        ).all()
    assert token_hashes == [
        sha256(result.verification_token.get_secret_value().encode("ascii")).digest()
    ]


def test_token_insert_failure_rolls_back_new_user(database, emails, monkeypatch):
    engine, register, *_ = database
    first = register(registration_input(emails[0]))
    monkeypatch.setattr(
        registration, "token_urlsafe", lambda _: first.verification_token.get_secret_value()
    )

    with pytest.raises(IntegrityError) as error:
        register(registration_input(emails[1]))

    assert isinstance(error.value.orig, UniqueViolation)
    assert error.value.orig.diag.constraint_name == "uq_email_verification_token_hash"
    with engine.connect() as connection:
        assert connection.scalars(
            select(User.id).where(User.email.in_(emails))
        ).all() == [first.user_id]
        assert connection.scalars(
            select(EmailVerificationToken.user_id).where(
                EmailVerificationToken.token_hash
                == sha256(first.verification_token.get_secret_value().encode("ascii")).digest()
            )
        ).all() == [first.user_id]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("names", "   "),
        ("surnames", "a" * 101),
        ("email", "invalid-email"),
        ("password", "short"),
        ("password", chr(233) * 37),
    ],
)
def test_registration_input_rejects_invalid_values(field, value):
    data = registration_input("ana@example.com").model_dump()
    data[field] = value
    with pytest.raises(ValidationError) as error:
        RegistrationInput.model_validate(data)

    assert error.value.errors(include_input=False)[0]["loc"] == (field,)


def test_health_access_requires_active_account_and_current_affirmative_consent(database, emails):
    engine, register, runner, authorize, _ = database
    accepted = register(registration_input(emails[0], authorized=True))
    declined = register(registration_input(emails[1]))

    with pytest.raises(consent.HealthDataAuthorizationRequired):
        runner.run(authorize(accepted.user_id, VERSIONS.health_data_version))

    with engine.begin() as connection:
        connection.execute(
            update(User).where(User.id.in_([accepted.user_id, declined.user_id])).values(
                account_status="active", email_verified_at=text("now()")
            )
        )

    runner.run(authorize(accepted.user_id, VERSIONS.health_data_version))
    with pytest.raises(consent.HealthDataAuthorizationRequired):
        runner.run(authorize(accepted.user_id, "health-v2"))
    with pytest.raises(consent.HealthDataAuthorizationRequired):
        runner.run(authorize(declined.user_id, VERSIONS.health_data_version))


def test_stale_consent_version_does_not_create_account(database, emails):
    engine, register, *_ = database
    old_versions = VERSIONS.model_copy(update={"privacy_version": "privacy-older"})
    with pytest.raises(registration.ConsentVersionMismatch):
        register(registration_input(emails[0], versions=old_versions))

    with engine.connect() as connection:
        assert connection.scalar(select(User.id).where(User.email == emails[0])) is None


@pytest.mark.parametrize("field,value", [("terms_accepted", False), ("terms_accepted", 1),
                                        ("health_data_authorized", "false")])
def test_consent_requires_explicit_boolean_decisions(field, value):
    data = registration_input("ana@example.com").model_dump()
    data["consent"][field] = value
    with pytest.raises(ValidationError):
        RegistrationInput.model_validate(data)


def test_registration_workflow_checks_csrf_and_sends_only_after_commit(database, emails):
    engine, _, runner, _, sessions = database
    origin = "https://app.example.com"
    csrf = CsrfProtection(b"c" * 32, frozenset({origin}))
    csrf_token = csrf.issue()

    async def verify_delivery(recipient, secret):
        with engine.connect() as connection:
            token_hash = connection.scalar(
                select(EmailVerificationToken.token_hash)
                .join(User, User.id == EmailVerificationToken.user_id)
                .where(User.email == recipient)
            )
        assert token_hash == sha256(secret.get_secret_value().encode("ascii")).digest()

    sender = AsyncMock()
    sender.send.side_effect = verify_delivery

    async def run():
        async with FakeRedis() as redis, sessions() as session:
            workflow = RegistrationWorkflow(
                csrf=csrf,
                rate_limiter=RegistrationRateLimiter(
                    redis, key_secret=b"r" * 32,
                    per_ip=RateLimit(3, 60), per_email=RateLimit(3, 60),
                ),
                email_sender=sender,
                consent_versions=VERSIONS,
                verification_ttl=VERIFICATION_TTL, environment="test",
            )
            data = registration_input(emails[0])
            with pytest.raises(CsrfRejected):
                await workflow.run(session, data, RegistrationContext(
                    "192.0.2.4", "https://other.example.com", csrf_token, csrf_token
                ))
            assert await redis.dbsize() == 0
            sender.send.assert_not_called()

            context = RegistrationContext("192.0.2.4", origin, csrf_token, csrf_token)
            assert await workflow.run(session, data, context) is None
            assert await workflow.run(session, data, context) is None
            sender.send.assert_awaited_once()

    runner.run(run())


def test_consent_history_is_append_only_and_latest_denial_is_enforced(database, emails):
    engine, register, runner, authorize, sessions = database
    email = emails[0]
    user = register(registration_input(email, authorized=True))
    with engine.begin() as connection:
        connection.execute(update(User).where(User.id == user.user_id).values(
            account_status="active", email_verified_at=text("now()")
        ))
    with pytest.raises(DBAPIError, match="Consent evidence is append-only"):
        with engine.begin() as connection:
            connection.execute(update(ConsentEvidence).where(
                ConsentEvidence.user_id == user.user_id
            ).values(accepted=False))

    async def withdraw():
        async with sessions() as session:
            await consent.update_account_consent(
                session, user.user_id, registration_input(email, authorized=False).consent,
                current_versions=VERSIONS, environment="test",
            )

    runner.run(authorize(user.user_id, VERSIONS.health_data_version))
    runner.run(withdraw())
    with pytest.raises(consent.HealthDataAuthorizationRequired):
        runner.run(authorize(user.user_id, VERSIONS.health_data_version))
    with engine.connect() as connection:
        assert connection.scalars(select(ConsentEvidence.accepted).where(
            ConsentEvidence.user_id == user.user_id, ConsentEvidence.document_kind == "health_data",
        ).order_by(ConsentEvidence.id)).all() == [True, False]


def test_login_creates_session_and_refresh_only_after_valid_credentials(database, emails):
    engine, register, runner, _, sessions = database
    email = emails[0]
    user = register(registration_input(email))

    async def authenticate(password):
        async with sessions() as session:
            return await login.login_user(session, LoginInput(email=email.upper(), password=password))

    with pytest.raises(login.InvalidCredentials):
        runner.run(authenticate(PASSWORD))
    with engine.begin() as connection:
        connection.execute(update(User).where(User.id == user.user_id).values(
            account_status="active", email_verified_at=text("now()")
        ))

    for _ in range(5):
        with pytest.raises(login.InvalidCredentials):
            runner.run(authenticate("wrong-password"))
    with pytest.raises(login.InvalidCredentials):
        runner.run(authenticate(PASSWORD))

    with engine.begin() as connection:
        assert connection.scalar(select(AuthSession.id).where(AuthSession.user_id == user.user_id)) is None
        state = connection.execute(select(User.__table__).where(User.id == user.user_id)).one()
        assert state.failed_login_attempts == 5 and state.login_locked_until is not None
        connection.execute(update(User).where(User.id == user.user_id).values(
            login_locked_until=text("now() - interval '1 second'")
        ))

    result = runner.run(authenticate(PASSWORD))
    with engine.connect() as connection:
        session = connection.execute(
            select(AuthSession.__table__).where(AuthSession.id == result.session_id)
        ).one()
        refresh = connection.execute(
            select(AuthRefreshToken.__table__).where(AuthRefreshToken.session_id == session.id)
        ).one()
        state = connection.execute(select(User.__table__).where(User.id == user.user_id)).one()

    assert session.user_id == user.user_id == result.user_id
    assert session.auth_version_at_creation == result.auth_version
    assert session.absolute_expires_at - session.created_at == timedelta(hours=24)
    assert refresh.token_hash == sha256(result.refresh_token.get_secret_value().encode("ascii")).digest()
    assert refresh.expires_at == session.absolute_expires_at
    assert refresh.issued_at == session.created_at
    assert state.failed_login_attempts == 0 and state.login_locked_until is None

def test_http_login_refresh_reuse_and_inactivity(database, emails, tmp_path):
    import hmac
    import os
    from datetime import timezone
    from http.cookies import SimpleCookie
    from ipaddress import ip_address
    from secrets import token_urlsafe

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi import Depends
    from httpx import ASGITransport, AsyncClient
    from pydantic import SecretStr
    from redis.asyncio import Redis

    from app.api.login import require_access_session
    from app.main import create_app
    from app.registration_settings import RegistrationSettings

    redis_url = os.environ.get("TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Set TEST_REDIS_URL to exercise login over real Redis")

    engine, register, runner, _, _ = database
    email = emails[0]
    user = register(registration_input(email))
    with engine.begin() as connection:
        connection.execute(update(User).where(User.id == user.user_id).values(
            account_status="active", email_verified_at=text("now()")
        ))

    another = register(registration_input(emails[1]))

    key_path = tmp_path / "test-jwt.pem"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path.write_bytes(private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    origin = "https://app.example.com"
    rate_key = uuid4().hex
    ip = str(ip_address(f"2001:db8::{uuid4().hex[:4]}:{uuid4().hex[:4]}"))
    account_key = hmac.digest(rate_key.encode(), email.encode(), "sha256").hex()
    keys = (f"rl:{{login}}:ip:{ip}", f"rl:{{login}}:email:{account_key}")
    refresh_keys = [f"rl:{{refresh}}:ip:{ip}"]
    settings = RegistrationSettings(
        _env_file=None, environment="test", public_registration_enabled=False,
        DATABASE_URL=engine.url.render_as_string(hide_password=False),
        allowed_origins={origin}, csrf_key="c" * 32, rate_limit_key=rate_key,
        redis_url=redis_url, jwt_private_key_file=key_path,
        smtp_host="localhost", smtp_sender="no-reply@example.com",
        verification_page="https://app.example.com/verify",
        **VERSIONS.model_dump(), verification_ttl_minutes=30,
        registration_ip_requests=5, registration_ip_window_seconds=60,
        registration_email_requests=2, registration_email_window_seconds=900,
    )
    app = create_app(settings)

    @app.get("/protected")
    async def protected(claims=Depends(require_access_session)):
        return {"user_id": claims.user_id}

    async def run():
        async with (
            app.router.lifespan_context(app),
            Redis.from_url(redis_url) as redis,
            AsyncClient(
                transport=ASGITransport(app=app, client=(ip, 3000)),
                base_url="https://api.example.com",
            ) as http,
        ):
            try:
                csrf = await http.get("/api/v1/auth/csrf", headers={"Origin": origin})
                headers = {"Origin": origin, "X-CSRF-Token": csrf.json()["csrf_token"]}
                url = "/api/v1/auth/login"
                body = {"email": email.upper(), "password": PASSWORD}
                assert (await http.post(url, json=body)).status_code == 403
                wrong = await http.post(url, json={**body, "password": "wrong"}, headers=headers)
                assert wrong.status_code == 401
                for key in keys:
                    seconds, microseconds = await redis.time()
                    now_ms = seconds * 1000 + microseconds // 1000
                    await redis.zadd(key, {str(n): now_ms for n in range(30)})
                    limited = await http.post(url, json=body, headers=headers)
                    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
                    await redis.delete(key)

                response = await http.post(url, json=body, headers=headers)
                assert response.status_code == 200
                assert response.headers["cache-control"] == "no-store"
                payload = response.json()
                assert set(payload) == {"access_token", "token_type", "expires_in"}
                assert payload["token_type"] == "Bearer" and payload["expires_in"] == 900
                assert response.headers["X-CSRF-Token"] != headers["X-CSRF-Token"]
                cookies = SimpleCookie()
                for value in response.headers.get_list("set-cookie"):
                    cookies.load(value)
                refresh = cookies["__Host-gv_refresh"]
                assert refresh["httponly"] and refresh["secure"] and refresh["samesite"] == "strict"
                assert refresh["path"] == "/" and not refresh["domain"]
                assert 86395 <= int(refresh["max-age"]) <= 86400

                signer = app.state.access_token_signer
                claims = signer.decode(payload["access_token"])
                assert claims.user_id == user.user_id
                access = {"Authorization": f"Bearer {payload['access_token']}"}
                assert (await http.get("/protected", headers=access)).status_code == 200

                profile_url = "/api/v1/me"
                assert (await http.get(profile_url)).status_code == 401
                profile = await http.get(profile_url, headers=access)
                assert profile.status_code == 200 and profile.headers["Cache-Control"] == "no-store"
                assert set(profile.json()) == {"id", "names", "surnames", "email", "updated_at"}
                assert profile.json()["id"] == str(user.user_id)
                assert profile.json()["email"] == email

                csrf_headers = {
                    **access, "Origin": origin, "X-CSRF-Token": response.headers["X-CSRF-Token"],
                }
                assert (await http.patch(profile_url, json={"names": "Luz"}, headers=access)).status_code == 403
                for rejected in ({}, {"names": None}, {"surnames": "  "}, {"names": "a" * 81},
                                 {"email": "different@example.com"}, {"id": str(another.user_id)}):
                    result = await http.patch(profile_url, json=rejected, headers=csrf_headers)
                    assert result.status_code == 400

                changed = await http.patch(profile_url, json={"names": "  Luz  "}, headers=csrf_headers)
                assert changed.status_code == 200
                assert changed.json()["names"] == "Luz"
                assert changed.json()["surnames"] == profile.json()["surnames"]
                assert changed.json()["updated_at"] != profile.json()["updated_at"]
                assert (await http.get(profile_url, headers=access)).json() == changed.json()
                with engine.connect() as connection:
                    assert connection.scalar(select(User.names).where(User.id == another.user_id)) == "Ana"
                with engine.begin() as connection:
                    stored_hash = connection.scalar(select(AuthRefreshToken.token_hash).where(
                        AuthRefreshToken.session_id == claims.session_id
                    ))
                    assert stored_hash == sha256(refresh.value.encode("ascii")).digest()
                    now = connection.scalar(text("SELECT clock_timestamp()"))
                    session_id = uuid4()
                    connection.execute(AuthSession.__table__.insert().values(
                        id=session_id, user_id=user.user_id, auth_version_at_creation=claims.auth_version,
                        created_at=now - timedelta(hours=1),
                        last_activity_at=now - timedelta(minutes=30),
                        absolute_expires_at=now + timedelta(hours=23),
                    ))

                fresh_jwt = signer.issue(login.LoginSession(
                    user.user_id, session_id, claims.auth_version,
                    now.astimezone(timezone.utc), now + timedelta(hours=23), SecretStr("unused"),
                ))
                assert signer.decode(fresh_jwt).session_id == session_id
                denied = await http.get("/protected", headers={"Authorization": f"Bearer {fresh_jwt}"})
                assert denied.status_code == 401
                with engine.connect() as connection:
                    last_activity = connection.scalar(select(AuthSession.last_activity_at).where(
                        AuthSession.id == session_id
                    ))
                assert last_activity == now - timedelta(minutes=30)
                idle_raw = token_urlsafe(32)
                with engine.begin() as connection:
                    connection.execute(AuthRefreshToken.__table__.insert().values(
                        session_id=session_id, token_hash=sha256(idle_raw.encode()).digest(),
                        issued_at=now - timedelta(hours=1), expires_at=now + timedelta(hours=23),
                    ))
                    initial_session = connection.execute(select(AuthSession.__table__).where(
                        AuthSession.id == claims.session_id
                    )).one()

                refresh_url = "/api/v1/auth/refresh"
                csrf_value = response.headers["X-CSRF-Token"]
                refresh_keys.extend([
                    f"rl:{{refresh}}:session:{session_id}",
                    f"rl:{{refresh}}:session:{claims.session_id}",
                ])

                def refresh_headers(raw_token, csrf_token):
                    return {
                        "Origin": origin, "X-CSRF-Token": csrf_token,
                        "Cookie": f"__Host-gv_refresh={raw_token}; __Host-gv_csrf={csrf_token}",
                    }

                assert (await http.post(refresh_url)).status_code == 403
                idle = await http.post(refresh_url, headers=refresh_headers(idle_raw, csrf_value))
                assert idle.status_code == 401 and "Max-Age=0" in idle.headers["set-cookie"]

                rotating = await http.post(refresh_url, headers=refresh_headers(refresh.value, csrf_value))
                assert rotating.status_code == 200
                assert rotating.json()["access_token"] != payload["access_token"]
                assert signer.decode(rotating.json()["access_token"]).session_id == claims.session_id
                new_csrf = rotating.headers["X-CSRF-Token"]
                assert new_csrf != csrf_value
                next_cookie = SimpleCookie()
                next_cookie.load(rotating.headers.get_list("set-cookie")[0])
                successor = next_cookie["__Host-gv_refresh"].value
                assert successor != refresh.value

                with engine.connect() as connection:
                    tokens = connection.execute(select(AuthRefreshToken.__table__).where(
                        AuthRefreshToken.session_id == claims.session_id
                    ).order_by(AuthRefreshToken.issued_at)).all()
                    current_session = connection.execute(select(AuthSession.__table__).where(
                        AuthSession.id == claims.session_id
                    )).one()
                assert len(tokens) == 2
                assert tokens[0].consumed_at is not None and tokens[0].replaced_by_token_id == tokens[1].id
                assert tokens[1].token_hash == sha256(successor.encode()).digest()
                assert tokens[1].expires_at == initial_session.absolute_expires_at
                assert current_session.absolute_expires_at == initial_session.absolute_expires_at
                assert current_session.last_activity_at >= initial_session.last_activity_at

                reused = await http.post(refresh_url, headers=refresh_headers(refresh.value, new_csrf))
                assert reused.status_code == 401
                assert (await http.post(
                    refresh_url, headers=refresh_headers(successor, new_csrf)
                )).status_code == 401
                assert (await http.get("/protected", headers=access)).status_code == 401
                assert (await http.get("/api/v1/me", headers=access)).status_code == 401
                with engine.connect() as connection:
                    assert connection.scalar(select(AuthSession.revoke_reason).where(
                        AuthSession.id == claims.session_id
                    )) == "refresh_reuse"
                    assert connection.scalar(select(AuthRefreshToken.revoke_reason).where(
                        AuthRefreshToken.id == tokens[1].id
                    )) == "refresh_reuse"
                    assert set(connection.scalars(select(AuditEvent.event_type).where(
                        AuditEvent.session_id == claims.session_id
                    ))) == {"refresh_rotated", "refresh_reuse_detected"}

                fresh_csrf = await http.get("/api/v1/auth/csrf", headers={"Origin": origin})
                signed_in = await http.post(url, json=body, headers={
                    "Origin": origin, "X-CSRF-Token": fresh_csrf.json()["csrf_token"]
                })
                assert signed_in.status_code == 200
                concurrent_session = signer.decode(signed_in.json()["access_token"]).session_id
                refresh_keys.append(f"rl:{{refresh}}:session:{concurrent_session}")
                new_cookies = SimpleCookie()
                new_cookies.load(signed_in.headers.get_list("set-cookie")[0])
                same_request = refresh_headers(
                    new_cookies["__Host-gv_refresh"].value, signed_in.headers["X-CSRF-Token"]
                )
                attempts = await asyncio.gather(
                    http.post(refresh_url, headers=same_request),
                    http.post(refresh_url, headers=same_request),
                )
                assert sorted(result.status_code for result in attempts) == [200, 401]
                with engine.connect() as connection:
                    assert connection.scalar(select(AuthSession.revoke_reason).where(
                        AuthSession.id == concurrent_session
                    )) == "refresh_reuse"

                async def start_device():
                    token = await http.get("/api/v1/auth/csrf", headers={"Origin": origin})
                    signed = await http.post(url, json=body, headers={
                        "Origin": origin, "X-CSRF-Token": token.json()["csrf_token"],
                    })
                    assert signed.status_code == 200
                    cookies = SimpleCookie()
                    cookies.load(signed.headers.get_list("set-cookie")[0])
                    jwt_token = signed.json()["access_token"]
                    return (
                        signer.decode(jwt_token).session_id,
                        jwt_token,
                        refresh_headers(
                            cookies["__Host-gv_refresh"].value, signed.headers["X-CSRF-Token"]
                        ),
                    )

                device, device_jwt, device_headers = await start_device()
                other_device, other_jwt, other_headers = await start_device()
                refresh_keys.append(f"rl:{{refresh}}:session:{device}")
                logout_url = "/api/v1/auth/logout"
                access_headers = {"Authorization": f"Bearer {device_jwt}"}
                assert (await http.post(logout_url, headers={
                    **device_headers, "X-CSRF-Token": "invalid",
                })).status_code == 403
                assert (await http.get("/protected", headers=access_headers)).status_code == 200

                # The bearer identifies the target even if the browser supplies a different cookie.
                closed = await http.post(logout_url, headers={**other_headers, **access_headers})
                assert closed.status_code == 204 and not closed.content
                deleted = SimpleCookie()
                for value in closed.headers.get_list("set-cookie"):
                    deleted.load(value)
                assert set(deleted) == {"__Host-gv_refresh", "__Host-gv_csrf"}
                for cookie in deleted.values():
                    assert cookie["max-age"] == "0" and cookie["secure"] and cookie["path"] == "/"
                assert deleted["__Host-gv_refresh"]["httponly"]

                assert (await http.post(logout_url, headers={"Origin": origin})).status_code == 204
                assert (await http.post(logout_url)).status_code == 403
                assert (await http.get("/protected", headers=access_headers)).status_code == 401
                assert (await http.post(refresh_url, headers=device_headers)).status_code == 401
                assert (await http.get("/protected", headers={
                    "Authorization": f"Bearer {other_jwt}",
                })).status_code == 200

                # An invalid or expired bearer falls back to the valid refresh cookie.
                assert (await http.post(logout_url, headers={
                    **other_headers, "Authorization": "Bearer invalid",
                })).status_code == 204
                with engine.connect() as connection:
                    for target in (device, other_device):
                        assert connection.scalar(select(AuthSession.revoke_reason).where(
                            AuthSession.id == target
                        )) == "logout"
                        assert connection.scalar(select(AuthRefreshToken.revoke_reason).where(
                            AuthRefreshToken.session_id == target
                        )) == "logout"
                        assert connection.scalars(select(AuditEvent.event_type).where(
                            AuditEvent.session_id == target
                        )).all() == ["logout"]

                from app.infrastructure.email.verification import VerificationDeliveryError

                _, email_jwt, email_headers = await start_device()
                email_headers["Authorization"] = f"Bearer {email_jwt}"
                changed_address = f"{uuid4()}@example.com"
                emails.append(changed_address)
                profile_key = hmac.digest(rate_key.encode(), str(user.user_id).encode(), "sha256").hex()
                refresh_keys.extend((f"rl:{{profile}}:ip:{ip}", f"rl:{{profile}}:email:{profile_key}"))
                sender = AsyncMock()
                app.state.profile_verification_sender = sender
                change_url = "/api/v1/me/email-change"
                confirmation_url = f"{change_url}/confirm"
                change_body = {"email": changed_address.upper(), "current_password": PASSWORD}
                assert (await http.post(change_url, json=change_body)).status_code == 403
                assert (await http.post(change_url, json={
                    **change_body, "current_password": "incorrect",
                }, headers=email_headers)).status_code == 403
                assert (await http.post(change_url, json={
                    **change_body, "email": emails[1],
                }, headers=email_headers)).status_code == 409

                sender.send.side_effect = VerificationDeliveryError
                assert (await http.post(change_url, json=change_body, headers=email_headers)).status_code == 503
                old_token = sender.send.call_args.args[1].get_secret_value()
                with engine.connect() as connection:
                    assert connection.scalar(select(User.email).where(User.id == user.user_id)) == email
                    assert connection.scalar(select(PendingEmailChange.token_hash).where(
                        PendingEmailChange.user_id == user.user_id,
                    )) == sha256(old_token.encode()).digest()

                sender.send.side_effect = None
                assert (await http.post(change_url, json=change_body, headers=email_headers)).status_code == 202
                new_email, secret = sender.send.call_args.args
                assert new_email == changed_address and sender.send.call_args.kwargs == {"email_change": True}
                assert (await http.post(confirmation_url, json={"token": old_token}, headers=email_headers)).status_code == 400
                assert (await http.post(confirmation_url, json={
                    "token": secret.get_secret_value(),
                }, headers=email_headers)).status_code == 204
                assert (await http.post(confirmation_url, json={
                    "token": secret.get_secret_value(),
                }, headers=email_headers)).status_code == 400
                with engine.connect() as connection:
                    assert connection.scalar(select(User.email).where(User.id == user.user_id)) == changed_address
                    assert connection.scalar(select(PendingEmailChange.user_id).where(
                        PendingEmailChange.user_id == user.user_id,
                    )) is None

                changed_key = hmac.digest(rate_key.encode(), changed_address.encode(), "sha256").hex()
                refresh_keys.append(f"rl:{{login}}:email:{changed_key}")

                async def login_with_password(password):
                    fresh = await http.get("/api/v1/auth/csrf", headers={"Origin": origin})
                    return await http.post(url, json={"email": changed_address, "password": password},
                                           headers={"Origin": origin, "X-CSRF-Token": fresh.json()["csrf_token"]})

                password_url = "/api/v1/me/password"
                new_password = "Replacement-password-321"
                change = {"current_password": PASSWORD, "new_password": new_password}
                initiator = signer.decode(email_jwt)
                blocked_key = f"rl:{{password}}:blocked:{user.user_id}"
                failures_key = f"rl:{{password}}:failures:{user.user_id}"
                refresh_keys.extend((
                    blocked_key, failures_key, f"rl:{{password}}:ip:{ip}",
                    f"rl:{{password}}:session:{initiator.session_id}",
                ))
                assert (await http.patch(password_url, json=change)).status_code == 403
                assert (await http.patch(password_url, json={
                    **change, "new_password": "short",
                }, headers=email_headers)).status_code == 400
                for attempt in range(5):
                    denied = await http.patch(password_url, json={
                        **change, "current_password": "incorrect",
                    }, headers=email_headers)
                    assert denied.status_code == (429 if attempt == 4 else 401)
                blocked = await http.patch(password_url, json=change, headers=email_headers)
                assert blocked.status_code == 429 and 0 < int(blocked.headers["Retry-After"]) <= 900

                other_login = await login_with_password(PASSWORD)
                assert other_login.status_code == 200
                other_jwt = other_login.json()["access_token"]
                other_claims = signer.decode(other_jwt)
                refresh_keys.append(f"rl:{{refresh}}:session:{other_claims.session_id}")
                other_cookies = SimpleCookie()
                other_cookies.load(other_login.headers.get_list("set-cookie")[0])
                other_refresh = refresh_headers(
                    other_cookies["__Host-gv_refresh"].value, other_login.headers["X-CSRF-Token"]
                )

                # Simulate the end of the Redis failure window and temporary block.
                await redis.delete(blocked_key, failures_key)
                result = await http.patch(password_url, json=change, headers=email_headers)
                assert result.status_code == 204
                expired_cookies = SimpleCookie()
                for value in result.headers.get_list("set-cookie"):
                    expired_cookies.load(value)
                assert set(expired_cookies) == {"__Host-gv_refresh", "__Host-gv_csrf"}
                assert all(cookie["max-age"] == "0" for cookie in expired_cookies.values())
                assert (await http.get("/api/v1/me", headers=email_headers)).status_code == 401
                assert (await http.get("/api/v1/me", headers={
                    "Authorization": f"Bearer {other_jwt}",
                })).status_code == 401
                assert (await http.post(refresh_url, headers=other_refresh)).status_code == 401

                with engine.connect() as connection:
                    version = connection.scalar(select(User.auth_version).where(User.id == user.user_id))
                    assert version == initiator.auth_version + 1
                    for active_id in (initiator.session_id, other_claims.session_id):
                        assert connection.scalar(select(AuthSession.revoke_reason).where(
                            AuthSession.id == active_id,
                        )) == "password_change"
                        assert connection.scalar(select(AuthRefreshToken.revoke_reason).where(
                            AuthRefreshToken.session_id == active_id,
                        )) == "password_change"
                    assert connection.scalar(select(AuditEvent.outcome).where(
                        AuditEvent.user_id == user.user_id, AuditEvent.event_type == "password_changed",
                    )) == "success"
                assert (await login_with_password(PASSWORD)).status_code == 401
                prior = await login_with_password(new_password)
                assert prior.status_code == 200

                recovery_url = "/api/v1/auth/password-recovery"
                unknown = f"{uuid4()}@example.com"
                unknown_key = hmac.digest(rate_key.encode(), unknown.encode(), "sha256").hex()
                refresh_keys.extend((
                    f"rl:{{recovery}}:ip-hour:{ip}", f"rl:{{recovery}}:ip-burst:{ip}",
                    f"rl:{{recovery}}:account:{unknown_key}", f"rl:{{recovery}}:account:{changed_key}",
                    f"rl:{{recovery}}:confirm:{ip}",
                ))
                recovery_headers = {"Origin": origin, "X-CSRF-Token": prior.headers["X-CSRF-Token"]}
                sender.reset_mock()
                assert (await http.post(recovery_url, json={"email": unknown})).status_code == 403
                generic = await http.post(recovery_url, json={"email": unknown}, headers=recovery_headers)
                assert generic.status_code == 202 and not sender.send.called
                raw_tokens = []
                for issuance in range(3):
                    issued = await http.post(recovery_url, json={"email": changed_address.upper()},
                                             headers=recovery_headers)
                    assert issued.status_code == 202 and issued.json() == generic.json()
                    recipient, recovery_secret = sender.send.call_args.args
                    assert recipient == changed_address
                    assert sender.send.call_args.kwargs == {"password_recovery": True}
                    raw_tokens.append(recovery_secret.get_secret_value())
                    if issuance == 1:
                        with engine.begin() as connection:
                            connection.execute(update(PasswordRecoveryToken).where(
                                PasswordRecoveryToken.token_hash == sha256(raw_tokens[-1].encode()).digest(),
                            ).values(
                                issued_at=text("now() - interval '31 minutes'"),
                                expires_at=text("now() - interval '1 minute'"),
                            ))
                        expired = await http.post(f"{recovery_url}/confirm", json={
                            "token": raw_tokens[-1], "new_password": "Would-be-password-654",
                        }, headers=recovery_headers)
                        assert expired.status_code == 401

                suppressed = await http.post(recovery_url, json={"email": changed_address},
                                             headers=recovery_headers)
                assert suppressed.status_code == 202 and suppressed.json() == generic.json()
                assert sender.send.await_count == 3
                burst = await http.post(recovery_url, json={"email": unknown}, headers=recovery_headers)
                assert burst.status_code == 429 and "Retry-After" in burst.headers

                with engine.connect() as connection:
                    recovery_tokens = connection.execute(select(PasswordRecoveryToken.__table__).where(
                        PasswordRecoveryToken.user_id == user.user_id,
                    ).order_by(PasswordRecoveryToken.issued_at)).all()
                    assert {row.token_hash for row in recovery_tokens} == {
                        sha256(raw.encode()).digest() for raw in raw_tokens
                    }
                    assert all(row.expires_at - row.issued_at == timedelta(minutes=30)
                               for row in recovery_tokens)
                    assert all(row.revoked_at is not None for row in recovery_tokens[:2])

                confirmation_url = f"{recovery_url}/confirm"
                final_password = "Recovered-password-456"
                data = {"token": raw_tokens[-1], "new_password": final_password}
                assert (await http.post(confirmation_url, json=data)).status_code == 403
                assert (await http.post(confirmation_url, json={
                    **data, "token": raw_tokens[0],
                }, headers=recovery_headers)).status_code == 401
                assert (await http.post(confirmation_url, json={
                    **data, "new_password": "short",
                }, headers=recovery_headers)).status_code == 400
                confirmed = await http.post(confirmation_url, json=data, headers=recovery_headers)
                assert confirmed.status_code == 204
                assert all("Max-Age=0" in cookie for cookie in confirmed.headers.get_list("set-cookie"))
                fresh = await http.get("/api/v1/auth/csrf", headers={"Origin": origin})
                assert (await http.post(confirmation_url, json=data, headers={
                    "Origin": origin, "X-CSRF-Token": fresh.json()["csrf_token"],
                })).status_code == 401
                prior_jwt = prior.json()["access_token"]
                assert (await http.get("/api/v1/me", headers={
                    "Authorization": f"Bearer {prior_jwt}",
                })).status_code == 401
                with engine.connect() as connection:
                    assert connection.scalar(select(AuthSession.revoke_reason).where(
                        AuthSession.id == signer.decode(prior_jwt).session_id,
                    )) == "password_recovery"
                    assert connection.scalar(select(PasswordRecoveryToken.consumed_at).where(
                        PasswordRecoveryToken.id == recovery_tokens[-1].id,
                    )) is not None
                    assert connection.scalar(select(AuditEvent.outcome).where(
                        AuditEvent.user_id == user.user_id,
                        AuditEvent.event_type == "password_recovery_completed",
                    )) == "success"
                assert (await login_with_password(new_password)).status_code == 401
                assert (await login_with_password(final_password)).status_code == 200

            finally:
                await redis.delete(*keys, *refresh_keys)

    runner.run(run())


def test_http_create_glucose_measurement_requires_consent_and_isolates_accounts(database, emails, tmp_path):
    from datetime import datetime, timezone
    from uuid import UUID

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app
    from app.application.glucose.purge import purge_due_measurements
    from app.models import GlucoseMeasurement, GlucoseMeasurementEdit
    from sqlalchemy import event
    from app.registration_settings import RegistrationSettings

    engine, register, runner, _, sessions = database
    owner = register(registration_input(emails[0], authorized=True))
    other = register(registration_input(emails[1], authorized=True))
    with engine.begin() as connection:
        connection.execute(update(User).where(User.id.in_([owner.user_id, other.user_id])).values(
            account_status="active", email_verified_at=text("now()"),
        ))

    key_path = tmp_path / "glucose-jwt.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    origin = "https://app.example.com"
    app = create_app(RegistrationSettings(
        _env_file=None, environment="test", public_registration_enabled=False,
        DATABASE_URL=engine.url.render_as_string(hide_password=False),
        allowed_origins={origin}, csrf_key="c" * 32, rate_limit_key="r" * 32,
        redis_url="redis://127.0.0.1:16379/15", jwt_private_key_file=key_path,
        smtp_host="localhost", smtp_sender="no-reply@example.com",
        verification_page="https://app.example.com/verify", **VERSIONS.model_dump(),
        verification_ttl_minutes=30, registration_ip_requests=5, registration_ip_window_seconds=60,
        registration_email_requests=2, registration_email_window_seconds=900,
    ))

    async def run():
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app, client=("192.0.2.7", 3000)),
                base_url="https://api.example.com",
            ) as http,
        ):
            session_ids = []
            tokens = []
            for email in emails:
                async with sessions() as db:
                    result = await login.login_user(db, LoginInput(email=email, password=PASSWORD))
                session_ids.append(result.session_id)
                tokens.append(app.state.access_token_signer.issue(result))

            csrf = await http.get("/api/v1/auth/csrf", headers={"Origin": origin})
            csrf_headers = {"Origin": origin, "X-CSRF-Token": csrf.json()["csrf_token"]}
            one = {**csrf_headers, "Authorization": f"Bearer {tokens[0]}"}
            two = {**csrf_headers, "Authorization": f"Bearer {tokens[1]}"}
            url = "/api/v1/glucose/measurements"
            measured = datetime.now(timezone.utc) - timedelta(hours=1)
            data = {"value": 123.45, "unit": "mg/dL", "measured_at": measured.isoformat(),
                    "context": "fasting", "notes": "Sintetica"}
            assert (await http.post(url, json=data, headers=csrf_headers)).status_code == 401
            assert (await http.post(url, json=data, headers={
                "Authorization": one["Authorization"], "Origin": origin,
            })).status_code == 403
            assert (await http.post(url, json=data, headers={**one, "X-CSRF-Token": "x"})).status_code == 403
            for invalid in (
                {"value": 0}, {"value": True}, {"value": "123"}, {"value": 600.01},
                {"value": 1.09, "unit": "mmol/L"}, {"value": 123.456}, {"unit": "invalid"},
                {"context": "invalid"}, {"notes": "x" * 501},
                {"measured_at": "2026-01-01T09:00:00"}, {"measured_at": "2026-02-31T09:00:00Z"},
                {"measured_at": (measured + timedelta(days=1)).isoformat()},
                {"measured_at": (measured - timedelta(days=366)).isoformat()},
                {"user_id": str(other.user_id)}, {"confirm_duplicate": "true"},
            ):
                denied = await http.post(url, json={**data, **invalid}, headers=one)
                assert denied.status_code == 400, denied.text

            assert (await http.get(url)).status_code == 401
            assert (await http.get(url, headers=one)).json() == {"items": [], "next_offset": None}
            first = await http.post(url, json=data, headers=one)
            assert first.status_code == 201, first.text
            assert first.headers["cache-control"] == "no-store"
            assert first.json()["value"] == "123.45" and first.json()["unit"] == "mg/dL"
            assert "user_id" not in first.json()
            assert datetime.fromisoformat(first.json()["measured_at"]) == measured
            assert datetime.fromisoformat(first.json()["created_at"]) > measured
            assert (await http.post(url, json=data, headers=one)).status_code == 409
            assert (await http.post(url, json={**data, "confirm_duplicate": True}, headers=one)).status_code == 201

            separate = await http.post(url, json=data, headers=two)
            assert separate.status_code == 201
            omitted = await http.post(url, json={
                "value": 1.1, "unit": "mmol/L", "measured_at": (measured - timedelta(minutes=15)).isoformat(),
            }, headers=two)
            assert omitted.status_code == 201 and omitted.json()["context"] is None
            other_id = separate.json()["id"]
            older_id = omitted.json()["id"]
            history = await http.get(url, headers=two)
            assert history.status_code == 200 and history.headers["cache-control"] == "no-store"
            assert [item["id"] for item in history.json()["items"]] == [other_id, older_id]
            assert all("notes" not in item and "user_id" not in item for item in history.json()["items"])
            ascending = await http.get(url, params={"order": "asc", "limit": 1}, headers=two)
            assert ascending.json()["items"][0]["id"] == older_id
            assert ascending.json()["next_offset"] == 1
            page = await http.get(url, params={"order": "asc", "limit": 1, "offset": 1}, headers=two)
            assert page.json()["items"][0]["id"] == other_id and page.json()["next_offset"] is None
            filtered = await http.get(url, params={
                "from_at": measured.isoformat(), "to_at": measured.isoformat(), "context": "fasting",
            }, headers=two)
            assert [item["id"] for item in filtered.json()["items"]] == [other_id]
            for invalid in ({"from_at": measured.isoformat(), "to_at": (measured - timedelta(days=1)).isoformat()},
                            {"from_at": "bad-date"}, {"limit": 101}, {"context": "invalid"},
                            {"user_id": str(owner.user_id)}):
                assert (await http.get(url, params=invalid, headers=two)).status_code == 400
            primary_id = first.json()["id"]
            detail = await http.get(f"{url}/{primary_id}", headers=one)
            assert detail.status_code == 200 and detail.headers["cache-control"] == "no-store"
            assert detail.json() == first.json()
            foreign = await http.get(f"{url}/{primary_id}", headers=two)
            absent = await http.get(f"{url}/{uuid4()}", headers=two)
            assert foreign.status_code == absent.status_code == 404
            assert foreign.json() == absent.json()
            edit_url = f"{url}/{primary_id}"
            edit = {"expected_version": 1, "value": 124.5, "notes": None}
            assert detail.json()["version"] == 1 and detail.json()["updated_at"] is None
            assert (await http.patch(edit_url, json=edit, headers=two)).status_code == 404
            assert (await http.patch(edit_url, json=edit, headers={
                "Authorization": one["Authorization"], "Origin": origin,
            })).status_code == 403
            for invalid in (
                {"expected_version": "1", "value": 123}, {"expected_version": 1},
                {"expected_version": 1, "value": None}, {"expected_version": 1, "unit": "mmol/L"},
                {"expected_version": 1, "user_id": str(other.user_id)},
                {"expected_version": 1, "measured_at": (measured + timedelta(days=1)).isoformat()},
            ):
                assert (await http.patch(edit_url, json=invalid, headers=one)).status_code == 400

            def fail_audit(*args):
                raise IntegrityError("simulated audit failure", None, RuntimeError("audit unavailable"))

            event.listen(GlucoseMeasurementEdit, "before_insert", fail_audit)
            try:
                unavailable = await http.patch(edit_url, json=edit, headers=one)
                assert unavailable.status_code == 503
            finally:
                event.remove(GlucoseMeasurementEdit, "before_insert", fail_audit)

            assert (await http.get(edit_url, headers=one)).json() == first.json()
            attempts = await asyncio.gather(
                http.patch(edit_url, json=edit, headers=one),
                http.patch(edit_url, json={**edit, "value": 125.5}, headers=one),
            )
            assert sorted(result.status_code for result in attempts) == [200, 409]
            edited = next(result.json() for result in attempts if result.status_code == 200)
            assert edited["version"] == 2 and edited["id"] == primary_id
            assert edited["created_at"] == first.json()["created_at"]
            assert edited["updated_at"] is not None and edited["notes"] is None
            with engine.connect() as connection:
                entry = connection.execute(select(GlucoseMeasurementEdit.__table__).where(
                    GlucoseMeasurementEdit.user_id == owner.user_id,
                )).one()
                assert str(entry.measurement_id) == primary_id
                assert entry.changes == {
                    "value": {"before": "123.45", "after": edited["value"]},
                    "notes": {"before": "Sintetica", "after": None},
                }
            assert (await http.get(edit_url, headers=one)).json() == edited
            confirmation = {"confirm": True, "expected_version": edited["version"]}
            assert (await http.request("DELETE", edit_url, json=confirmation, headers=two)).status_code == 404
            assert (await http.request("DELETE", edit_url, json=confirmation, headers={
                **one, "X-CSRF-Token": "invalid",
            })).status_code == 403
            assert (await http.request("DELETE", edit_url, json={
                **confirmation, "confirm": False,
            }, headers=one)).status_code == 400
            assert (await http.request("DELETE", edit_url, json={
                **confirmation, "expected_version": 1,
            }, headers=one)).status_code == 409

            def fail_delete_audit(mapper, connection, event_row):
                if event_row.event_type == "glucose_measurement_deleted":
                    raise IntegrityError("simulated delete audit failure", None, RuntimeError("audit unavailable"))

            event.listen(AuditEvent, "before_insert", fail_delete_audit)
            try:
                failed = await http.request("DELETE", edit_url, json=confirmation, headers=one)
                assert failed.status_code == 503
            finally:
                event.remove(AuditEvent, "before_insert", fail_delete_audit)
            assert (await http.get(edit_url, headers=one)).status_code == 200

            response = await http.request("DELETE", edit_url, json=confirmation, headers=one)
            assert response.status_code == 204 and not response.content
            assert (await http.request("DELETE", edit_url, json=confirmation, headers=one)).status_code == 404
            assert (await http.get(edit_url, headers=one)).status_code == 404
            assert (await http.patch(edit_url, json={**edit, "expected_version": 2}, headers=one)).status_code == 404
            remaining = await http.get(url, headers=one)
            assert len(remaining.json()["items"]) == 1
            assert remaining.json()["items"][0]["id"] != primary_id
            assert len((await http.get(url, headers=two)).json()["items"]) == 2

            statistics_url = "/api/v1/glucose/statistics"
            assert (await http.get(statistics_url)).status_code == 401
            own_stats = await http.get(statistics_url, headers=one)
            assert own_stats.status_code == 200 and own_stats.headers["cache-control"] == "no-store"
            own = own_stats.json()
            assert own["count"] == 1 and own["average"] == "123.45"
            assert datetime.fromisoformat(own["to_at"]) - datetime.fromisoformat(own["from_at"]) == timedelta(days=30)

            mixed_stats = await http.get(statistics_url, headers=two)
            assert mixed_stats.status_code == 200
            mixed = mixed_stats.json()
            assert (mixed["unit"], mixed["count"], mixed["average"], mixed["minimum"], mixed["maximum"]) == (
                "mg/dL", 2, "71.64", "19.82", "123.45",
            )
            mmol = (await http.get(statistics_url, params={"unit": "mmol/L"}, headers=two)).json()
            assert (mmol["unit"], mmol["count"], mmol["average"], mmol["minimum"], mmol["maximum"]) == (
                "mmol/L", 2, "3.98", "1.10", "6.85",
            )
            assert (await http.get(f"{url}/{older_id}", headers=two)).json()["value"] == "1.1"

            period = {"from_at": measured.isoformat(), "to_at": measured.isoformat()}
            exact = (await http.get(statistics_url, params={**period, "context": "fasting"}, headers=two)).json()
            assert exact["count"] == 1 and exact["context"] == "fasting"
            empty = (await http.get(statistics_url, params={**period, "context": "other"}, headers=two)).json()
            assert (empty["count"], empty["average"], empty["minimum"], empty["maximum"]) == (0, None, None, None)
            for invalid in (
                {"from_at": measured.isoformat()}, {"unit": "invalid"},
                {"from_at": measured.isoformat(), "to_at": (measured - timedelta(days=1)).isoformat()},
                {"user_id": str(owner.user_id)},
            ):
                assert (await http.get(statistics_url, params=invalid, headers=two)).status_code == 400

            evolution_url = "/api/v1/glucose/evolution"
            assert (await http.get(evolution_url)).status_code == 401
            own_evolution = await http.get(evolution_url, headers=one)
            assert own_evolution.status_code == 200 and own_evolution.headers["cache-control"] == "no-store"
            assert len(own_evolution.json()["points"]) == 1
            assert own_evolution.json()["points"][0]["id"] == remaining.json()["items"][0]["id"]

            for preset in (None, 7, 30, 90):
                params = {} if preset is None else {"days": preset}
                evolution = (await http.get(evolution_url, headers=two, params=params)).json()
                assert datetime.fromisoformat(evolution["to_at"]) - datetime.fromisoformat(evolution["from_at"]) == timedelta(days=preset or 30)
                assert [point["id"] for point in evolution["points"]] == [older_id, other_id]
                assert evolution["next_offset"] is None

            first_page = (await http.get(evolution_url, headers=two, params={
                "limit": 1, "unit": "mmol/L",
            })).json()
            assert first_page["points"][0]["id"] == older_id
            assert first_page["points"][0]["value"] == "1.10" and first_page["next_offset"] == 1
            next_page = (await http.get(evolution_url, headers=two, params={
                "limit": 1, "unit": "mmol/L", "offset": first_page["next_offset"],
                "from_at": first_page["from_at"], "to_at": first_page["to_at"],
            })).json()
            assert next_page["points"][0]["id"] == other_id
            assert next_page["points"][0]["value"] == "6.85" and next_page["next_offset"] is None
            assert (await http.get(f"{url}/{other_id}", headers=two)).json()["value"] == "123.45"

            exact_points = (await http.get(evolution_url, params={**period, "context": "fasting"}, headers=two)).json()
            assert [point["id"] for point in exact_points["points"]] == [other_id]
            empty_points = (await http.get(evolution_url, params={**period, "context": "other"}, headers=two)).json()
            assert empty_points["points"] == [] and empty_points["next_offset"] is None
            for invalid in ({"days": 14}, {"days": 7, **period}, {"from_at": period["from_at"]},
                            {"limit": 501}, {"user_id": str(owner.user_id)}):
                assert (await http.get(evolution_url, params=invalid, headers=two)).status_code == 400

            with engine.connect() as connection:
                tombstone = connection.execute(select(GlucoseMeasurement.__table__).where(
                    GlucoseMeasurement.id == UUID(primary_id),
                )).one()
                assert tombstone.purge_after - tombstone.deleted_at == timedelta(days=30)
                delete_event = connection.execute(select(AuditEvent.__table__).where(
                    AuditEvent.user_id == owner.user_id, AuditEvent.event_type == "glucose_measurement_deleted",
                )).one()
                assert delete_event.metadata == {"measurement_id": primary_id}
            async with sessions() as db:
                assert await purge_due_measurements(db) == 0




            async with sessions() as db:
                await consent.update_account_consent(
                    db, other.user_id, registration_input(emails[1], authorized=False).consent,
                    current_versions=VERSIONS, environment="test",
                )
            assert (await http.post(url, json=data, headers=two)).status_code == 403
            assert (await http.get(url, headers=two)).status_code == 403
            assert (await http.get(f"{url}/{other_id}", headers=two)).status_code == 403
            assert (await http.get(statistics_url, headers=two)).status_code == 403
            assert (await http.get(evolution_url, headers=two)).status_code == 403
            assert (await http.patch(f"{url}/{other_id}", json=edit, headers=two)).status_code == 403

            with engine.begin() as connection:
                connection.execute(update(AuthSession).where(AuthSession.id == session_ids[0]).values(
                    revoked_at=text("now()"), revoke_reason="logout",
                ))
                owners = connection.scalars(select(GlucoseMeasurement.user_id)).all()
                assert owners.count(owner.user_id) == owners.count(other.user_id) == 2
                audit = connection.execute(select(AuditEvent.__table__).where(
                    AuditEvent.event_type == "glucose_measurement_created",
                    AuditEvent.user_id.in_([owner.user_id, other.user_id]),
                )).all()
                assert len(audit) == 4
                assert all(not row.metadata for row in audit)
            assert (await http.post(url, json=data, headers=one)).status_code == 401
            assert (await http.get(url, headers=one)).status_code == 401
            assert (await http.get(f"{url}/{primary_id}", headers=one)).status_code == 401
            assert (await http.get(statistics_url, headers=one)).status_code == 401
            assert (await http.get(evolution_url, headers=one)).status_code == 401
            assert (await http.patch(edit_url, json=edit, headers=one)).status_code == 401
            assert (await http.request("DELETE", edit_url, json=confirmation, headers=one)).status_code == 401

            # Simulate a deadline already reached without deleting any real data.
            with engine.begin() as connection:
                connection.execute(update(GlucoseMeasurement).where(
                    GlucoseMeasurement.id == tombstone.id,
                ).values(deleted_at=text("now() - interval '721 hours'"),
                         purge_after=text("now() - interval '1 hour'")))
            purge_event_filter = (
                AuditEvent.event_type == "glucose_measurement_purged",
                AuditEvent.event_metadata["measurement_id"].astext == primary_id,
            )
            try:
                async with sessions() as db:
                    assert await purge_due_measurements(db) == 1
                    assert await purge_due_measurements(db) == 0
                with engine.connect() as connection:
                    assert connection.scalar(select(GlucoseMeasurement.id).where(
                        GlucoseMeasurement.id == tombstone.id,
                    )) is None
                    assert connection.scalar(select(GlucoseMeasurementEdit.id).where(
                        GlucoseMeasurementEdit.measurement_id == tombstone.id,
                    )) is None
                    assert connection.scalar(select(AuditEvent.id).where(*purge_event_filter)) is not None
            finally:
                with engine.begin() as connection:
                    connection.execute(delete(AuditEvent).where(*purge_event_filter))


    runner.run(run())
