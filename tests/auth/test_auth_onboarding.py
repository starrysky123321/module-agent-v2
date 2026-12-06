import time

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from module_agent.auth.adapters.database.repository import InMemoryUserRepository
from module_agent.auth.api.dependencies import get_user_repository
from module_agent.auth.api.router import auth_router
from module_agent.auth.security import InvalidTokenError, create_access_token, decode_access_token, hash_password, verify_password
from module_agent.memory.adapters.database.repository import InMemoryMemoryRepository
from module_agent.memory.api.router import get_memory_service
from module_agent.memory.application.service import MemoryService


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def context():
    app = FastAPI()
    repository = InMemoryUserRepository()
    memory = MemoryService(InMemoryMemoryRepository())
    async def user_override():
        return repository

    async def memory_override():
        return memory

    app.dependency_overrides[get_user_repository] = user_override
    app.dependency_overrides[get_memory_service] = memory_override
    app.include_router(auth_router, prefix='/api/v1')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        yield client, memory


async def register(client, **overrides):
    data = {'username': 'alice', 'email': 'alice@example.com', 'password': 'secret1'} | overrides
    return await client.post('/api/v1/auth/register', json=data)


@pytest.mark.anyio
async def test_registration_login_and_me(context):
    client, memory = context
    response = await register(client)
    assert response.status_code == 200
    body = response.json()
    assert body['token_type'] == 'bearer'
    assert 'password_hash' not in body['user']
    assert body['user']['research_profile']['research_topics'] == []
    assert (await register(client)).status_code == 409
    assert (await register(client, username='bob')).status_code == 409
    assert (await client.post('/api/v1/auth/login', json={'account': 'alice', 'password': 'wrong'})).status_code == 401
    for account in ('alice', 'alice@example.com'):
        assert (await client.post('/api/v1/auth/login', json={'account': account, 'password': 'secret1'})).status_code == 200
    assert (await client.get('/api/v1/auth/me')).status_code == 401
    assert (await client.get('/api/v1/auth/me', headers={'Authorization': 'Bearer invalid'})).status_code == 401
    assert (await client.get('/api/v1/auth/me', headers={'Authorization': 'Bearer ' + body['access_token']})).json() == body['user']


@pytest.mark.anyio
async def test_onboarding(context):
    client, memory = context
    body = (await register(client)).json()
    headers = {'Authorization': 'Bearer ' + body['access_token']}
    response = await client.post('/api/v1/auth/onboarding', headers=headers, json={
        'topics': ['AI'], 'keywords': ['agents'], 'preferred_frameworks': ['torch']})
    assert response.status_code == 200
    assert response.json()['onboarding_completed'] is True
    profile = response.json()['research_profile']
    assert profile['research_topics'] == ['AI']
    assert profile['keywords'] == ['agents']
    assert profile['preferred_frameworks'] == ['torch']
    response = await client.post('/api/v1/auth/onboarding', headers=headers, json={'skip': True, 'topics': ['ignored']})
    assert response.json()['onboarding_completed'] is True
    assert response.json()['research_profile']['research_topics'] == ['AI']


def test_security(monkeypatch):
    hashed = hash_password('secret1')
    assert verify_password('secret1', hashed)
    assert not verify_password('wrong', hashed)
    assert not verify_password('secret1', 'bad')
    token = create_access_token('id', 'alice')
    assert decode_access_token(token)['sub'] == 'id'
    with pytest.raises(InvalidTokenError):
        decode_access_token(token + 'x')
    monkeypatch.setattr(time, 'time', lambda: 9999999999)
    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


@pytest.mark.anyio
async def test_production_middleware():
    from module_agent.api.auth import register_api_auth_middleware
    from module_agent.shared.config import AppSettings

    app = FastAPI()
    repository = InMemoryUserRepository()
    memory = MemoryService(InMemoryMemoryRepository())

    async def user_override():
        return repository

    async def memory_override():
        return memory

    app.dependency_overrides[get_user_repository] = user_override
    app.dependency_overrides[get_memory_service] = memory_override
    register_api_auth_middleware(app, AppSettings(_env_file=None, app_env='production', api_auth_token='api-secret'))
    app.include_router(auth_router, prefix='/api/v1')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        body = (await register(client)).json()
        assert (await client.post('/api/v1/auth/login', json={'account': 'alice', 'password': 'secret1'})).status_code == 200
        headers = {'Authorization': 'Bearer ' + body['access_token']}
        assert (await client.get('/api/v1/auth/me', headers=headers)).status_code == 200
        assert (await client.post('/api/v1/auth/onboarding', headers=headers, json={'skip': True})).status_code == 200
        assert (await client.get('/private', headers=headers)).status_code == 401


@pytest.mark.anyio
async def test_registration_persists_typed_research_profile(context):
    client, _ = context
    response = await register(client, research_profile={
        "occupation": "算法工程师", "education": "硕士",
        "research_topics": [" RAG ", "rag", "代码生成"],
        "current_research": "低资源问答中的检索评测",
        "personalization_enabled": False,
    })
    profile = response.json()["user"]["research_profile"]
    assert response.json()["user"]["onboarding_completed"]
    assert profile["research_topics"] == ["RAG", "代码生成"]
    assert profile["occupation"] == "算法工程师"
    assert profile["education"] == "硕士"
    assert profile["current_research"] == "低资源问答中的检索评测"
    assert not profile["personalization_enabled"]
    headers = {"Authorization": "Bearer " + response.json()["access_token"]}
    assert (await client.get("/api/v1/auth/me", headers=headers)).json()["research_profile"] == profile
