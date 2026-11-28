[← 10. 웹 UI, REST API 및 JSON-RPC](10_web_ui_and_rpc.md) | [목차](00_README.md)

# 11. 테스트, MuJoCo 시뮬레이션 및 개발/기여 워크플로

## 이 문서에서 배우는 것
- 이 레포지토리의 **2단계 테스트 체계(`pytest` 단위 테스트 + `run_scenarios.py` 대화 시나리오 테스트)**를 이해한다.
- 실물 로봇 없이 **MuJoCo 3D 시뮬레이터**로 전체 앱을 띄우는 스크립트(`run_sim_mujoco.ps1` / `.sh`)의 동작을 파악한다.
- CI가 강제하는 **코드 품질 게이트(`ruff`, `mypy --strict`, `pytest`, `uv.lock`)**와 코딩 컨벤션을 익힌다.
- 새 기능을 추가할 때 코드를 어느 위치에 배치해야 하는지 의사결정 가이드를 정리한다.

---

## 핵심 개념 & 큰 그림

### 개발 → 검증 → 시뮬레이션 → PR 게이트 흐름

```mermaid
flowchart LR
    Dev["코드/프로필/도구 작성"] --> Unit["1. pytest tests/ -v\n(모듈 단위·통합 검증)"]
    Unit --> Scen["2. scripts/run_scenarios.py\n(--target offline / live / sim)"]
    Scen --> Sim["3. run_sim_mujoco.ps1 / .sh\n(MuJoCo 데몬 + 웹 UI 실제 확인)"]
    Sim --> Gate["4. CI 로컬 게이트\nruff check + ruff format + mypy + pytest"]
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 / 디렉터리 | 핵심 대상 | 역할 |
| :--- | :--- | :--- |
| `tests/` | `test_*.py`, `tests/tools/test_*.py` | `src/` 구조를 미러링한 단위·통합 테스트 스위트 |
| `tests/scenarios/` | `*.toml` (`tool_motion.toml`, `tool_pomodoro_lifecycle.toml` 등) | 선언적 다중 턴 대화 시나리오 정의 |
| `scripts/run_scenarios.py`, `scripts/scenario_kit/` | `OfflineTarget`, `LiveTarget`, `SimTarget` | Fake Gemini / 실 API / MuJoCo 시뮬 대상 대화 E2E 검증 러너 |
| `run_sim_mujoco.ps1`, `run_sim_mujoco.sh` | (런처 스크립트) | 포트 정리 → `reachy-mini-daemon --sim` 기동 → 웹 UI 실행 |
| `pyproject.toml` | `[tool.ruff]`, `[tool.mypy]`, `[tool.uv]` | Ruff(119자, isort), Mypy strict(3.12), uv 의존성 오버라이드 |
| `AGENTS.md`, `CLAUDE.md` | (개발 규칙서) | 품질 기준, PR 규칙, 팀 협업 및 공모전 컨텍스트 |

---

## 동작 흐름 상세 해설

### 1. 테스트 피라미드 2단계
1. **단위 · 통합 테스트 (`pytest tests/ -v`)**:
   - `tests/` 트리는 `src/reachy_mini_conversation_app/`을 그대로 미러링합니다.
   - 주요 검증 영역: 백엔드 3종(`test_huggingface_realtime.py`, `test_openai_realtime.py`), 스탠바이·웨이크(`test_standby.py`), DoA(`test_sound_direction.py`), 모션(`test_moves.py`), 유휴 정책(`test_idle_policy.py`), 비전(`test_face_detector_3d.py`, `test_yolo_detector.py`), 기억/일정(`test_memory.py`, `test_get_schedule.py`), 뽀모도로(`test_pomodoro.py`), MCP/Tool Spaces(`test_mcp_client*.py`, `test_tool_space*.py`), 페르소나/라우트(`test_personality_*.py`, `test_profile_*.py`), 수명주기(`test_app_lifecycle.py`, `test_daemon_autostart.py`, `test_sleep_on_exit.py`).
2. **대화 시나리오 테스트 (`scripts/run_scenarios.py`)**:
   - `tests/scenarios/*.toml`에 정의된 대화 흐름(예: 일정 조회, 모션 호출, 뽀모도로 시작→상태→취소, 병렬 도구 호출, 부정 테스트)을 3가지 타깃으로 실행합니다.
     - `--target offline`: `OfflineTarget` (Fake Gemini로 파이프라인 로직 검증)
     - `--target live --group tool --repeat 3`: `LiveTarget` (실제 LLM 호출 통과율 측정)
     - `--target sim --group sleep [--voice]`: `SimTarget` (MuJoCo 시뮬레이터 연동 검증)

### 2. MuJoCo 3D 시뮬레이션 원클릭 실행 (`run_sim_mujoco.ps1` / `.sh`)
실물 로봇 없이 개발할 때 사용하는 실행 흐름입니다.
1. 기존에 떠 있던 대화 앱(`7860` 포트)을 종료해 포트 충돌을 정리합니다.
2. `http://127.0.0.1:8000/api/state/full`을 확인해 이미 실행 중인 데몬이 있으면 재사용하고, 없으면 `8000` 포트를 비운 뒤 `reachy-mini-daemon --sim`을 백그라운드(Windows는 새 PowerShell 창, macOS는 `mjpython`, Linux는 `--headless` 옵션 지원)로 띄웁니다.
3. 최대 `60초` 동안 1초마다 헬스체크가 `200 OK`를 반환할 때까지 대기합니다.
4. 브라우저로 `http://localhost:7860/#/`를 열고, `REACHY_MINI_HOST=localhost`, `REACHY_MINI_PORT=8000`, `REACHY_MINI_CUSTOM_PROFILE=desk_companion_ko`, `CONVERSATION_BACKEND=gemini` 환경변수로 `python -m reachy_mini_conversation_app.main --ui --profile desk_companion_ko`를 실행합니다.

### 3. 코드 품질 게이트 및 핵심 코딩 규칙 (`pyproject.toml`, `AGENTS.md`)
PR을 올리기 전 반드시 아래 4종 게이트를 통과해야 합니다(GitHub Actions CI에서도 Linux/macOS/Windows에 걸쳐 동일하게 검사).

```bash
ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v
```

- **Ruff 규칙**: 최대 줄 길이 `119`, 큰따옴표(`double`), `isort`는 `length-sort = true`, import 뒤 빈 줄 2개, `pydocstyle`(`D` 규칙 — 공개 API 한 줄 docstring 필수).
- **Mypy 규칙**: `strict = true`, `python_version = "3.12"`, 새로운 `# type: ignore` 남발 금지.
- **타이핑 주의사항**: Python `>=3.11` 호환을 위해 `list[str]`, `X | None` 등 모던 내장 제네릭을 쓰되 **PEP 695 문법(`type X = ...`, `def f[T](...)`)은 사용하지 않습니다**.
- **의존성 동기화**: `pyproject.toml` 수정 시 `uv lock`을 실행해 `uv.lock`을 맞춰야 합니다(`uv-lock-check.yml` CI 검증).
- **Windows 개발 주의**: 로그·한글 소스 인코딩 깨짐 방지를 위해 PowerShell에서 `$env:PYTHONUTF8 = "1"` 권장(또는 `run_sim_mujoco.ps1`처럼 UTF-8 인코딩 지정).

### 4. 기능 추가 시 코드 배치 의사결정 가이드 (`CLAUDE.md`)

| 추가하려는 기능의 성격 | 배치 위치 | 핵심 규칙 |
| :--- | :--- | :--- |
| LLM이 대화 중 요청해 실행하는 기능 | `src/reachy_mini_conversation_app/tools/<name>.py` | 파일 1개 = `Tool` 1개, 예외 대신 `{"error": ...}` 반환 |
| LLM 개입 없이 백그라운드 자율 동작 (센서/감지) | `audio/`, `vision/`, `sound_direction.py` 등 | `main.py` / `LocalStream` / `idle_policy.py`에 연결, 하드웨어 미지원 시 mock/폴백 제공 |
| 새 말투·규칙·도구 조합만 필요한 경우 | `profiles/<name>/profile.md` | Python 코드 없이 `+++` TOML + Markdown만 작성 |
| 외부 API 서비스 연동 | `mcp_client.py` / Hugging Face Tool Space | `tool-spaces add <owner/space>`로 로컬 환경 오염 없이 연동 |
| 새 환경설정 추가 | `config.py` + `.env.example` | `.env`나 시크릿은 절대 커밋 금지 |

---

## 핵심 포인트 / 주의사항
- **`AGENTS.md` 문서 규칙**: `docs/` 폴더 아래에 새 마크다운 문서를 임의로 추가하지 않고, 공식 사용자 문서는 루트 `README.md` 한 곳으로만 유지합니다.
- **오프라인·로컬 개발 팁**: `pyproject.toml`에 `override-dependencies`로 `onnxruntime>=1.28`이 설정되어 있으므로, 패키지 동기화 시 `pip`보다 `uv sync` 사용이 권장됩니다.

---

## 학습 체크포인트
1. 새로운 음성 명령 기능(예: "지금 실내 온도 알려줘")을 추가할 때 `tools/`와 `profiles/`에 각각 무엇을 추가해야 하나요?
2. 반대로 LLM이 부르지 않아도 사용자가 다가오면 자동으로 반응하는 기능을 만든다면 어디에 연결해야 하며, MuJoCo 시뮬레이터를 위해 어떤 고려가 필요한가요?
3. PR 전 로컬에서 반드시 실행해야 하는 4단계 검증 게이트 명령어 조합은 무엇인가요?

[← 10. 웹 UI, REST API 및 JSON-RPC](10_web_ui_and_rpc.md) | [목차](00_README.md)
