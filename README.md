# GearX
GearX discord bot

## 설정 메모

- `DASHBOARD_SESSION_SECRET`: 대시보드 세션 서명 키(16자 이상 무작위 값). 없거나 예전 기본값(`replace-me`)이면 기동하지 않는다.
  생성 예: `python -c "import secrets; print(secrets.token_urlsafe(48))"`. 키를 바꾸면 기존 로그인 세션은 모두 만료된다.

## 테스트

```bash
pip install -r requirements-dev.txt
python -m pytest -q tests
```
