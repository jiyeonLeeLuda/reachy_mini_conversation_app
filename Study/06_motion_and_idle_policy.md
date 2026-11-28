[← 05. 웨이크 워드와 음원 방향(DoA)](05_wake_word_and_doa.md) | [목차](00_README.md) | [다음: 07. LLM 도구, 백그라운드 작업 및 MCP →](07_tools_and_mcp.md)

# 06. 모션 제어 시스템과 유휴 행동 정책

## 이 문서에서 배우는 것
- `MovementManager`가 **단일 제어점(`set_target`)**과 **60 Hz 워커 스레드**로 모션 충돌을 방지하는 원리를 이해한다.
- 4가지 `Move` 구현체(`BreathingMove`, `DanceQueueMove`, `EmotionQueueMove`, `GotoQueueMove`)의 역할을 구분한다.
- 듣기 중 안테나 고정(freeze)과 말하기 중 얼굴 추적 앵커(`_track_anchor`) 합성이 어떻게 부드럽게 동작하는지 파악한다.
- 대화 비활성 `180초` 이후 `idle_policy.py`가 LLM 호출 없이 로컬에서 유휴 행동을 선택하는 규칙을 이해한다.

---

## 핵심 개념 & 큰 그림

### `MovementManager` 60 Hz 제어 루프 1틱의 흐름

```mermaid
flowchart TD
    Tick["루프 시작 (60 Hz / ~16.7ms 주기)"] --> Step1["1. _poll_signals()\n_command_queue 비우기\n(queue_move, clear_queue, set_listening,\nset_head_tracking, set_speaking)"]
    Step1 --> Step2["2. _update_primary_motion()\n현재 Move 완료 시 다음 Move 팝\n유휴(0.3s) 시 BreathingMove 자동 시작"]
    Step2 --> Step3["3. _get_primary_pose()\nMove.evaluate(t) 샘플링\n+ _track_anchor 합성 (말하기+얼굴추적 시)"]
    Step3 --> Step4["4. _calculate_blended_antennas()\n듣기 중 안테나 고정 / 0.4s 블렌드 복귀"]
    Step4 --> Step5["5. _issue_control_command()\nrobot.set_target(head, antennas, body_yaw)\n(유일한 모터 명령 전송 지점)"]
    Step5 --> Step6["6. _schedule_next_tick() & 상태 스냅샷 발행"]
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `moves.py` | `MovementManager`, `BreathingMove`, `MovementState`, `CONTROL_LOOP_FREQUENCY_HZ` | 60 Hz 실시간 제어 루프, 큐 관리, 호흡 모션, 안테나/추적 블렌딩 |
| `dance_emotion_moves.py` | `DanceQueueMove`, `EmotionQueueMove`, `GotoQueueMove` | SDK `Move` 인터페이스를 따르는 춤·감정·목표 이동 래퍼 3종 |
| `idle_policy.py` | `choose_idle_tool_call()`, `start_idle_tool_call()`, `_IDLE_TOOL_CANDIDATES` | 대화 180초 무활동 시 가중치 기반 로컬 유휴 도구 선택 및 실행 |

---

## 동작 흐름 상세 해설

### 1. `MovementManager`의 스레드 안전성과 단일 제어점 (`moves.py`)
- **왜 큐(`_command_queue`)를 쓰는가?**: 오디오/AI 백엔드(`asyncio` 스레드), DoA 감시 스레드, 웹 UI 등 여러 스레드가 동시에 움직임을 요청해도, 워커 스레드 혼자만 `MovementState`와 `move_queue`를 수정하고 틱당 **딱 한 번** `current_robot.set_target(head, antennas, body_yaw)`를 호출하도록 보장합니다.
- **설정 상수**: `CONTROL_LOOP_FREQUENCY_HZ = 60.0` (주석상 100 Hz 설계에서 60 Hz로 튜닝됨), `idle_inactivity_delay = 0.3`초, `set_target` 에러 로그는 1초 간격으로 스로틀링합니다.

### 2. 기본 모션(`Move`) 4종과 상호 배타적 실행
모든 기본 모션은 SDK의 `Move` 추상 클래스(`duration` 속성과 `evaluate(t) -> (head_pose, antennas, body_yaw)`)를 구현하며, `move_queue`에서 한 번에 하나씩 **순차 실행**됩니다.
1. **`BreathingMove`**: 0.3초 동안 새 모션이 없고 듣기 상태도 아니면 자동 진입합니다. 처음 `1.0초` 동안 현재 포즈에서 중립 자세로 선형 보간한 뒤, Z축 `5mm` 진폭(`0.1 Hz`) 호흡과 좌우 안테나 `±15°` 스웨이(`0.5 Hz`)를 무한 지속(`duration = inf`)합니다. 다른 모션이 큐에 들어오면 즉시 중단됩니다.
2. **`DanceQueueMove`**: `reachy_mini_dances_library`의 `DanceMove(move_name)`을 감쌉니다.
3. **`EmotionQueueMove`**: Hugging Face `RecordedMoves("pollen-robotics/reachy-mini-emotions-library")`의 감정 클립을 감쌉니다.
4. **`GotoQueueMove`**: 시작 포즈/안테나/몸통 각도에서 목표 포즈까지 `linear_pose_interpolation`으로 `duration`초 동안 부드럽게 보간합니다(`move_head`, `sweep_look`, `detect_face`, `SpeakerGaze`가 공통 사용).

### 3. 듣기·말하기·얼굴 추적 간의 상태 조율
로봇이 동시에 여러 감각 반응(사용자 응시, 듣기 반응, 감정 표현, 말하기 흔들림)을 자연스럽게 섞기 위해 3가지 계층이 협력합니다.
- **듣기 중 안테나 고정 (`set_listening`)**: 사용자가 말하기 시작하면(`0.15s` 디바운스) 현재 명령된 안테나 각도(`_listening_antennas`)를 스냅샷으로 얼리고 `BreathingMove`를 멈춥니다. 듣기가 끝나면 `_antenna_blend_duration = 0.4s` 동안 목표 안테나 각도로 선형 블렌딩해 튐(jump)을 방지합니다.
- **말하기 중 얼굴 추적 핸드오프 (`set_head_tracking`, `set_speaking`)**:
  - `head_tracking` 도구가 켜지면 `robot.start_head_tracking(weight=1.0)`로 데몬이 얼굴을 따라가게 합니다.
  - AI가 말을 시작(`set_speaking(True)`)하고 현재 얼굴이 잠금(`get_tracked_face(wait=False).detected`)되어 있으면, 현재 머리 포즈를 `self._track_anchor`로 저장한 뒤 데몬의 추적 가중치를 `0.0`으로 잠시 내립니다.
  - `_get_primary_pose()`는 `self._track_anchor`가 있을 때:
    - 큐된 모션이 없으면 앵커 포즈를 유지(사용자를 계속 바라봄)하고,
    - `EmotionQueueMove`가 실행 중이면 `compose_world_offset(self._track_anchor, head_pose)`로 **사용자를 바라본 상태 위에 감정 고개 움직임을 얹습니다.**
    - `DanceQueueMove`는 중립 기준에서 춤을 춥니다.
  - 발화가 끝나면(`set_speaking(False)`) 다시 `start_head_tracking(weight=1.0)`으로 데몬에 추적 제어권을 돌려줍니다.
- **오디오 반응 흔들림 (Wobbler)**: `main.py`에서 `robot.enable_wobbling()`을 켜두면 데몬 측에서 `push_audio_sample` 음성에 맞춰 미세한 말하기 모션을 추가로 합성합니다.

### 4. 로컬 유휴 행동 정책 (`idle_policy.py`)
`ConversationHandler.emit()`에서 `180.0초` 동안 대화 활동이 없고 `movement_manager.is_idle()`이 참이면, AI 모델에 불필요한 턴을 보내 과금하지 않고 **로컬에서** 유휴 도구를 골라 `BackgroundToolManager`로 실행합니다(`is_idle_tool_call=True`).
- **기본 후보 및 가중치 (`_IDLE_TOOL_CANDIDATES`)**:
  - `IdleDoNothing`: `60%` (가만히 있기)
  - `Dance`: `16%` (무작위 춤)
  - `PlayEmotion`: `16%` (무작위 감정 표현)
  - `MoveHead`: `8%` (`left`/`right`/`up`/`down`/`front` 중 무작위 시선)
- **자동 재정규화**: 현재 프로필에서 해당 도구가 비활성화되어 있으면 후보 목록에서 빠지고, `random.choices`가 남은 후보들의 가중치 비율대로 자동 재정규화해 선택합니다.

---

## 핵심 포인트 / 주의사항
1. **`stop(reset_to_neutral=False)`의 의미**: 수면 진입(`go_to_sleep`)이나 앱 종료 시에는 이미 `goto_sleep()`을 실행하거나 데몬에게 자세 복귀를 맡기기 위해 `reset_to_neutral=False`로 호출합니다. 반면 `reset_to_neutral=True`는 2초에 걸쳐 정면 중립 포즈로 복귀시킵니다.
2. **유휴 도구는 모델에 보고되지 않음**: `idle_policy.py`가 실행한 도구는 `is_idle_tool_call=True`로 표시되므로 `_handle_tool_result`가 모델에게 `function_call_output`이나 `response.create`를 보내지 않습니다(콘솔/오브 UI 알림용 `AdditionalOutputs`만 발행).

---

## 학습 체크포인트
1. AI가 말할 때 얼굴 추적(`_head_tracking`)을 끄지 않고 `weight=0.0` + `_track_anchor`로 전환하는 이유는 무엇일까요?
2. `EmotionQueueMove`와 `DanceQueueMove`가 `_track_anchor`가 있을 때 처리 방식이 다른 이유는 무엇인가요?
3. 현재 프로필에서 `dance` 도구를 비활성화했다면 `180초` 유휴 시 `idle_policy.py`는 어떻게 동작하나요?

[← 05. 웨이크 워드와 음원 방향(DoA)](05_wake_word_and_doa.md) | [목차](00_README.md) | [다음: 07. LLM 도구, 백그라운드 작업 및 MCP →](07_tools_and_mcp.md)
