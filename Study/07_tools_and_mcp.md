[← 06. 모션 제어와 유휴 행동 정책](06_motion_and_idle_policy.md) | [목차](00_README.md) | [다음: 08. 비전, 장기 기억 및 구글 캘린더 →](08_vision_memory_calendar.md)

# 07. LLM 도구(Tool) 프레임워크, 백그라운드 작업 및 MCP Tool Spaces

## 이 문서에서 배우는 것
- `Tool` 추상 클래스와 `ToolDependencies`를 통한 **동적 도구 로딩 및 레지스트리 관리** 구조를 이해한다.
- `BackgroundToolManager`가 뽀모도로 타이머 같은 장기 실행 도구를 대화 블로킹 없이 처리하고 결과를 알리는 흐름을 파악한다.
- `mcp_client.py`와 `tool_spaces.py`가 원격 Hugging Face Space MCP 도구를 로컬 캐시 기반으로 연동하는 방식을 배운다.
- 내장 도구 전체 카탈로그와 새 도구를 추가하는 표준 절차를 익힌다.

---

## 핵심 개념 & 큰 그림

### 도구 등록 및 비동기 실행 파이프라인

```mermaid
sequenceDiagram
    participant LLM as "실시간 AI 백엔드"
    participant Reg as "core_tools.py (ALL_TOOLS)"
    participant BTM as "BackgroundToolManager"
    participant Tool as "Tool.__call__ / RemoteMcpTool"

    Note over Reg: "initialize_tools(): 내장 + 외부 + MCP Tool Spaces 로드"
    LLM->>Reg: "tool_call (name, args_json, call_id)"
    Reg->>BTM: "start_tool(call_id, ToolCallRoutine)"
    BTM->>Tool: "asyncio.create_task(_run_tool)"
    Note over LLM,BTM: "대화 루프는 블로킹되지 않고 계속 동작 (task_status/cancel 가능)"
    Tool-->>BTM: "dict 반환 (에러 시 {'error': ...})"
    BTM->>BTM: "_notification_queue.put(ToolNotification)"
    BTM->>LLM: "_listener -> _handle_tool_result() -> 결과 전송 및 응답 생성"
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `tools/core_tools.py` | `Tool`, `ToolDependencies`, `RemoteMcpTool`, `initialize_tools()`, `dispatch_tool_call()` | 도구 인터페이스, 3소스 동적 레지스트리, 이름 충돌 검사, 디스패처 |
| `tools/background_tool_manager.py` | `BackgroundToolManager`, `BackgroundTool`, `ToolCallRoutine`, `ToolNotification` | 비동기 태스크 수명주기, 진행률/상태 조회, 취소, 완료 알림 큐 |
| `tools/tool_constants.py` | `ToolState`, `SystemTool` (`task_status`, `task_cancel`) | 백그라운드 도구 상태 및 항상 활성화되는 시스템 도구 상수 |
| `mcp_client.py` | `RemoteMcpToolClient`, `RemoteMcpServerConfig`, `RemoteToolSpec` | Streamable HTTP 기반 원격 MCP 도구 탐색 및 호출 |
| `tool_spaces.py` | `PREINSTALLED_TOOL_SPACE_SPECS`, `install_tool_space()`, `remove_tool_space()` | HF Space 유효성 검증, `installed_tool_spaces.json` 캐시 및 CLI 관리 |
| `tools/pomodoro_timer.py` | `PomodoroTimer` | 뽀모도로 집중/휴식 비동기 타이머 + `next_action` 체이닝 |
| `tools/task_status.py`, `task_cancel.py` | `TaskStatus`, `TaskCancel` | 실행 중 백그라운드 작업 경과 시간 조회 및 취소 (`tool_manager` 주입) |

---

## 동작 흐름 상세 해설

### 1. `Tool` 추상 클래스와 동적 레지스트리 (`core_tools.py`)
- **도구 규약**: 모든 도구는 `Tool`을 상속하며 `name`, `description`, `parameters_schema`(JSON Schema), `needs_response: ClassVar[bool] = True`, 그리고 `async def __call__(self, deps: ToolDependencies, **kwargs) -> dict[str, Any]`를 구현합니다.
- **예외 격리**: `_dispatch_tool_call()`은 예외를 잡아 `{"error": ...}` 딕셔너리로 변환하므로 단일 도구의 버그가 대화 루프를 죽이지 않습니다(`asyncio.CancelledError`는 `"Tool cancelled"`로 기록).
- **3대 도구 소스 결합 (`initialize_tools`)**:
  1. **내장 도구**: 활성 프로필의 `default_tools`(또는 `profile_toolsets.json` 오버라이드) 목록에 있는 `tools/<name>.py` 모듈 + `SystemTool`(`task_status`, `task_cancel`은 프로필 설정과 무관하게 항상 자동 포함).
  2. **외부 도구**: `REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY`에서 폴백 로딩(`AUTOLOAD_EXTERNAL_TOOLS=1`이면 디렉터리 내 모든 유효 `.py` 자동 추가).
  3. **원격 MCP Tool Spaces**: `<alias>__<tool>` 형식의 도구 ID를 `installed_tool_spaces.json` 매니페스트에서 찾아 `RemoteMcpTool` 어댑터로 감싸 등록.
- **시그니처 캐싱 & 충돌 방지**: `_tool_registry_signature()`(프로필, 디렉터리 경로들, autoload 여부, `instance_path`)가 같고 `force=False`이면 재로딩을 생략합니다. 반대로 서로 다른 소스에서 동일한 `Tool.name`이 발견되면 즉시 `RuntimeError`를 발생시켜 모호성을 차단합니다.
- **로컬 Fast-Path 최적화**: `pollen-robotics/reachy-mini-time-tool`은 `RemoteMcpTool.__call__`에서 원격 HTTP 대신 `_execute_local_time_tool()`을 실행해 1ms 미만으로 응답합니다.

### 2. `BackgroundToolManager`와 뽀모도로 타이머 (`background_tool_manager.py`, `pomodoro_timer.py`)
- `BackgroundToolManager`는 세션 시작 시 `start_up(tool_callbacks=[self._handle_tool_result])`로 `_listener`와 `_cleanup`(5분 주기) 태스크를 띄웁니다.
- `ToolCallRoutine.__call__`은 `SystemTool`(`task_status`, `task_cancel`)에만 보안을 위해 `tool_manager` 인자를 주입해 호출(`dispatch_tool_call_with_manager`)합니다.
- **안전 한도**: 최대 실행 시간 `_max_tool_duration_seconds = 86400`(1일), 완료 후 메모리 보관 `_max_tool_memory_seconds = 3600`(1시간).
- **뽀모도로 타이머 패턴**: `PomodoroTimer`는 `await asyncio.sleep(minutes * 60)`으로 논블로킹 대기하다가 완료 시 `next_action` 지시문을 포함한 `dict`를 반환합니다. 덕분에 백그라운드에서 타이머가 도는 동안에도 사용자는 로봇과 다른 대화를 나눌 수 있고, 중간에 `"남은 시간 알려줘"`(`task_status`)나 `"타이머 꺼줘"`(`task_cancel`)로 제어할 수 있습니다.

### 3. MCP 클라이언트 & Hugging Face Tool Spaces (`mcp_client.py`, `tool_spaces.py`)
- **설계 목표**: 서드파티 Python 코드를 로컬 환경에 `pip install`하지 않고도 Gradio 기반 HF Space의 `/gradio_api/mcp/` 엔드포인트를 안전하게 호출합니다.
- **네트워크 최소화**: 시작 시점과 프로필 전환 시에는 `installed_tool_spaces.json` 캐시(미생성 시 `PREINSTALLED_TOOL_SPACE_SPECS` 3종 — `search`, `time`, `weather` 시드)만 읽으므로 네트워크 프로빙 지연이 없습니다. 실제 HTTP 통신은 `tool-spaces add` 또는 도구 호출 시점에만 발생합니다.
- **보안 규칙**: `validate_http_mcp_url`은 `localhost`/`127.0.0.1` 외에는 HTTPS만 허용하고, `HF_TOKEN`은 `private=True`인 Space에만 전송합니다. 일시적 전송 실패(`McpToolInvocationError`) 시 `0.25s` 후 1회 재시도합니다.

---

## 내장 도구 전체 카탈로그

| 분류 | 도구 이름 (`name`) | 파일 | `needs_response` | 주요 기능 |
| :--- | :--- | :--- | :---: | :--- |
| **모션/감정** | `dance` / `stop_dance` | `dance.py`, `stop_dance.py` | `False` | `reachy_mini_dances_library` 춤 큐 적재 / 큐 비우기 |
| **모션/감정** | `play_emotion` / `stop_emotion` | `play_emotion.py`, `stop_emotion.py` | `False` | 42개 감정 인텐트를 HF 감정 데이터셋 클립으로 매핑 실행 / 중지 |
| **모션/시선** | `move_head` / `sweep_look` | `move_head.py`, `sweep_look.py` | `False` | 상하좌우정면 회전 / 좌우 훑어보기(`±0.9π` 몸통 회전 포함) |
| **모션/추적** | `head_tracking` | `head_tracking.py` | `False` | 데몬 얼굴 추적 On/Off (`set_head_tracking`) |
| **비전** | `camera` | `camera.py` | `True` | 현재 프레임 JPEG Base64 캡처 후 멀티모달 AI에 전달 |
| **비전** | `detect_face` | `detect_face.py` | `True` | 3D 안면 좌표 추정, 등록 사용자 이름 응답, `look_at` 시선 정렬 |
| **비전** | `detect_objects` | `detect_objects.py` | `True` | YOLOv8 객체 탐지 및 한국어 개수/위치 요약 |
| **수명/유휴** | `go_to_sleep` / `idle_do_nothing` | `go_to_sleep.py`, `idle_do_nothing.py` | `False` / `True` | 슬립 대기 또는 앱 종료 / 유휴 턴 정지 유지 |
| **기억** | `remember` / `forget` | `remember.py`, `forget.py` | `True` | 장기 기억(`memory.v1.json`) 저장 및 키워드 기반 삭제 |
| **생산성** | `pomodoro_timer` / `get_schedule` | `pomodoro_timer.py`, `get_schedule.py` | `True` | 집중/휴식 타이머 실행 / Google Calendar 오늘·내일 일정 조회 |
| **시스템** | `task_status` / `task_cancel` | `task_status.py`, `task_cancel.py` | `True` | 백그라운드 실행 태스크 목록·경과시간 확인 및 취소 |
| **MCP Space** | `pollen_robotics_reachy_mini_*` | `tool_spaces.py` (매니페스트) | `True` | 웹 검색(`search_web`), 날씨(`get_weather`), 시각(`get_time`) |

### 새 도구 추가하기 4단계
1. `src/reachy_mini_conversation_app/tools/<tool_name>.py` 파일 생성 및 `Tool` 서브클래스 작성 (`{"error": ...}` 반환 규칙 준수).
2. 사용할 프로필(`profiles/<name>/profile.md`)의 `default_tools`에 `<tool_name>` 추가.
3. 프롬프트 본문에 언제 이 도구를 호출할지 명확한 트리거 규칙 기술.
4. `tests/tools/`에 단위 테스트 작성 및 게이트 실행.

---

## 핵심 포인트 / 주의사항
- **`needs_response = False`의 의미**: `dance`, `move_head`, `play_emotion`, `go_to_sleep` 등은 도구 실행 완료 후 AI가 굳이 `"네, 춤췄습니다"`라고 한 번 더 말하지 않도록 `needs_response = False`로 설정되어 있습니다(단, 에러가 발생하면 에러를 알리기 위해 응답을 생성합니다).
- **Tool Space 이름 규칙**: `owner/space-name`은 `<alias>__<tool>`로 정규화되며 중복된 `space-name` 접두사는 `_clean_space_tool_name()`이 자동 축약합니다. 예: `pollen-robotics/reachy-mini-weather-tool` + `reachy_mini_weather_tool_get_weather` → `pollen_robotics_reachy_mini_weather_tool__get_weather`.

---

## 학습 체크포인트
1. `pomodoro_timer`처럼 수십 분 걸리는 도구를 실행하는 동안에도 사용자가 로봇에게 다른 질문을 하거나 `"남은 시간 알려줘"`라고 물을 수 있는 아키텍처적 이유는 무엇인가요?
2. `Tool` 구현체에서 예외를 `raise`하지 않고 `{"error": ...}`를 반환해야 하는 이유와, `SystemTool`에만 `tool_manager`가 주입되는 이유를 설명해 보세요.
3. `pollen-robotics/reachy-mini-time-tool`이 MCP 도구임에도 오프라인/저지연으로 `<1ms` 안에 응답하는 비밀은 어디에 있나요?

[← 06. 모션 제어와 유휴 행동 정책](06_motion_and_idle_policy.md) | [목차](00_README.md) | [다음: 08. 비전, 장기 기억 및 구글 캘린더 →](08_vision_memory_calendar.md)
