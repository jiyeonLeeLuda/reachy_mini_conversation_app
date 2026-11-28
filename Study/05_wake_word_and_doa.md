[← 04. 실시간 AI 대화 백엔드 3종](04_realtime_backends.md) | [목차](00_README.md) | [다음: 06. 모션 제어와 유휴 행동 정책 →](06_motion_and_idle_policy.md)

# 05. 슬립 대기, 웨이크 워드 감지 및 음원 방향(DoA) 시선 제어

## 이 문서에서 배우는 것
- **OpenAI 전사 기반 스탠바이**와 **Gemini 로컬 음향 웨이크워드(`openWakeWord`)** 두 경로의 아키텍처와 비용/반응성 차이를 이해한다.
- `WakeWordListener`의 논블로킹 큐, 16 kHz / 80 ms 청킹, ONNX 지연 로딩(lazy load) 설계를 파악한다.
- `SoundDirectionWatcher`와 `SpeakerGaze`가 reSpeaker DoA 각도를 로봇 머리 회전(yaw)으로 변환하고 5중 게이트로 시선을 제어하는 원리를 배운다.

---

## 핵심 개념 & 큰 그림

### 두 가지 슬립 대기 ↔ 웨이크업 아키텍처

```mermaid
flowchart TD
    Sleep["go_to_sleep 도구 호출"] --> Branch{"백엔드 / 설정 분기"}

    Branch -->|"Gemini + WAKE_WORD_ENABLED=1"| G1["1. goto_sleep() 취침 포즈\n2. Gemini 세션 완전 종료 (과금 0원)\n3. WakeWordListener.start()"]
    G1 --> G2["record_loop -> feed(raw PCM)\n-> 워커 스레드 16kHz 1280샘플 ONNX 추론"]
    G2 -->|"score >= 0.9997"| G3["call_soon_threadsafe(_on_wake_detected)\n-> mm.start() + enable_motors() + wake_up()\n-> exit_local_standby() -> 세션 재개"]

    Branch -->|"OpenAI + STANDBY_ON_SLEEP=1"| O1["1. goto_sleep() 취침 포즈\n2. ServerVad(create_response=False)\n(세션은 듣기 전용으로 유지)"]
    O1 --> O2["사용자 발화 전사 수신\nOpenAIRealtimeHandler._emit_transcript()"]
    O2 -->|"matches_wake_phrase() 참"| O3["wake_from_standby()\n-> mm.start() + wake_up() + DoA 시선\n-> create_response=True + 기상 인사"]
    O2 -->|"일반 발화 (2자 이상)"| O4["STANDBY_SLEEPING_PROMPT\n(4초 쿨다운으로 수면 중 안내)"]
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `audio/wake_word.py` | `WakeWordEngine` (Protocol), `WakeWordListener`, `matches_wake_phrase()`, `configured_wake_phrases()` | 전사 문구 매칭 유틸 + 스레드 격리형 로컬 음향 리스너 |
| `audio/wake_engines.py` | `OpenWakeWordEngine`, `MockWakeEngine`, `create_wake_engine()`, `_OWW_CONFIDENCE_THRESHOLD` | `openWakeWord` ONNX 추론 엔진, 테스트용 Mock 엔진, 팩토리 |
| `audio/models/reachy_mini_v4.onnx` | (번들 모델) | `"리치미니"` 한국어 로컬 웨이크워드 학습 모델 |
| `sound_direction.py` | `SoundDirectionWatcher`, `SpeakerGaze`, `doa_angle_to_head_yaw()`, `queue_gaze()` | reSpeaker DoA 폴링 스레드 및 히스테리시스 기반 시선 제어 |
| `console.py` | `_try_create_wake_listener()`, `_on_wake_detected()` | `LocalStream` 내 웨이크 리스너 생성 및 기상 시퀀스 실행 |
| `openai_realtime.py` | `enter_standby()`, `wake_from_standby()`, `_gaze_toward_wake_caller()` | OpenAI 전사 기반 스탠바이 및 기상 직후 DoA 시선 정렬 |

---

## 동작 흐름 상세 해설

### 1. OpenAI 전사 기반 스탠바이 (`openai_realtime.py`, `audio/wake_word.py`)
- **동작 원리**: WebSocket 연결을 끊지 않고 `ServerVad(create_response=False)`로 바꿔 자동 대답을 끕니다.
- **웨이크 문구 판별**: `DEFAULT_WAKE_PHRASES = ("깨어나", "리치미니", "일어나")` 또는 `REACHY_MINI_WAKE_PHRASES` 환경변수를 사용합니다. `matches_wake_phrase()`는 공백과 문장부호를 제거(`re.sub(r"[\W_]+", "", text.lower())`)한 뒤 부분 일치 여부로 판단합니다.
- **수면 중 오발화 대응**: 웨이크 문구가 아닌 2글자 이상 발화가 들어오면 `_send_standby_sleeping_notice()`가 `4.0`초 쿨다운으로 `"현재 수면 중입니다..."` 한 문장만 안내합니다.
- **장단점**: 재연결 지연이 없어 반응이 빠르지만, 대기 중에도 오디오 입력 토큰 과금이 계속 발생합니다. (또한 백그라운드 타이머인 뽀모도로가 수면 중 완료되면 `_handle_tool_result`가 자동으로 `wake_from_standby(greet=False)`를 먼저 호출해 누운 채 말하지 않게 합니다.)

### 2. 로컬 음향 웨이크워드 (`audio/wake_word.py`, `audio/wake_engines.py`)
- **설계 핵심**:
  1. **네이티브 라이브러리 충돌 회피 (Lazy Load)**: `LocalStream.__init__`에서는 `engine_factory`만 넘겨 `WakeWordListener`를 만들고, 실제 ONNX 모델 로딩은 첫 수면 진입 시 `WakeWordListener.start()`에서 수행합니다. 앱 시작 직후 GStreamer/MuJoCo 초기화와 `onnxruntime` 로딩이 겹치면 간헐적 segfault가 발생하기 때문입니다.
  2. **논블로킹 오디오 공급**: `record_loop()`가 `feed(sample_rate, pcm)`을 호출하면 `maxsize=64` 큐에 넣으며, 큐가 가득 차면 **가장 오래된 프레임을 버려** 오디오 루프를 절대 블로킹하지 않습니다.
  3. **전처리 및 청킹**: 워커 스레드(`_worker_loop`)에서 `_to_mono_1d()`로 스테레오를 모노로 합치고 `16 kHz`로 리샘플링한 뒤, `openWakeWord`가 요구하는 고정 `80 ms` (`_ENGINE_CHUNK_SAMPLES = 1280` 샘플) 단위로 잘라 `engine.process(chunk)`를 호출합니다.
  4. **임계값 및 쿨다운**: 번들 `reachy_mini_v4.onnx` 모델의 임계값은 `_OWW_CONFIDENCE_THRESHOLD = 0.9997`, 연속 청크 수 `WAKE_CONSECUTIVE_CHUNKS = 1`, 재감지 억제 쿨다운 `WAKE_COOLDOWN_S = 3.0`초입니다.
  5. **기상 시퀀스 (`_on_wake_detected`)**: 감지 시 `loop.call_soon_threadsafe`로 asyncio 루프에 기상 태스크를 올려 `wake_listener.stop()` → `movement_manager.start()` → `enable_motors()` → `wake_up()` → `enable_wobbling()` → `handler.exit_local_standby()` 순으로 복귀합니다.

> [!NOTE]
> `pyproject.toml`의 `[tool.uv] override-dependencies`를 보면 `onnxruntime>=1.28`로 오버라이드하고 `tflite-runtime`을 제외합니다. `reachy-mini` SDK가 핀하는 `onnxruntime==1.27.0`의 커널에서 `openWakeWord` feature extraction 점수가 ~0으로 깨지는 버그를 회피하기 위한 설정입니다.

### 3. 음원 방향(DoA) 추적과 시선 제어 (`sound_direction.py`)
- **DoA 폴링 (`SoundDirectionWatcher`)**: `REACHY_MINI_DOA_LOOK=1`일 때 `http://{host}:{port}/api/state/doa`를 `0.4s` 간격으로 조회합니다.
  - MuJoCo 시뮬레이터처럼 DoA 하드웨어가 없는 데몬은 `null` 또는 오류를 반환하므로, 연속 `DOA_FAILURE_LIMIT = 10`회 실패 시 경고 1회 후 스레드를 조용히 종료합니다.
- **좌표계 변환 (`doa_angle_to_head_yaw`)**:
  - reSpeaker 선형 어레이 기준: `0 rad` = 좌측, `π/2 rad` = 정면, `π rad` = 우측.
  - Reachy Mini `create_head_pose` 기준: 양수 `yaw` = 좌측 회전.
  - 변환 공식: `yaw = π/2 - angle`, 최대 각도 `±70°` (`MAX_HEAD_YAW_RAD`)로 클램핑합니다.
- **화자 시선 제어 (`SpeakerGaze.on_speech`) 5중 게이트**:
  1. `_is_enabled()`: 로봇이 스탠바이 중이 아닐 것(`not handler.in_standby`)
  2. `movement_manager.is_idle()`: 다른 춤·감정·이동 모션이 실행 중이 아닐 것
  3. `not getattr(movement_manager, "_head_tracking", False)`: 얼굴 추적이 켜져 있으면 얼굴 추적이 시선 주도권을 가짐
  4. 히스테리시스: 이전 yaw와 `DOA_TURN_THRESHOLD_RAD = 0.26 rad` (~15°) 이상 차이 날 때만 회전
  5. 쿨다운: 마지막 회전 후 `DOA_TURN_COOLDOWN_S = 1.5s` 이상 경과
- 모든 게이트를 통과하면 `queue_gaze()`가 `GotoQueueMove(..., duration=0.8)`을 모션 큐에 넣습니다. 또한 OpenAI 핸들러는 웨이크업 직후 `recent_speech_angle(10.0)`을 조회해 웨이크워드를 말한 사람 쪽으로 고개를 돌립니다.

---

## 핵심 포인트 / 주의사항
- **`WakeWordListener`의 `mm.start()` 순서**: `go_to_sleep_action`에서 수면 진입 시 `movement_manager.stop()`을 호출했으므로, 깨어날 때 `_on_wake_detected`나 `wake_from_standby`에서 **반드시 `mm.start()`를 다시 호출**해야 로봇이 수면 자세로 얼어붙지 않습니다.
- **`_local_standby`에서의 진단 로그**: `WakeWordListener`는 `25`청크마다 처리 청크 수와 최고 점수(`peak score`)를 로그로 남겨 "마이크 입력 자체가 0청크인지" vs "오디오는 들어오는데 점수가 임계값 미만인지" 쉽게 구분할 수 있게 합니다.

---

## 학습 체크포인트
1. 왜 `WakeWordListener`는 앱 시작 시점이 아니라 첫 수면 진입(`start()`) 시점에 ONNX 모델을 지연 로딩할까요?
2. `SpeakerGaze.on_speech()`가 모션을 실행하기 전에 검사하는 5가지 게이트 조건은 무엇인가요?
3. OpenAI 전사 스탠바이 경로에서 `REACHY_MINI_WAKE_PHRASES`를 바꿔도 로컬 `OpenWakeWordEngine`의 인식 단어는 바뀌지 않는 이유는 무엇일까요?

[← 04. 실시간 AI 대화 백엔드 3종](04_realtime_backends.md) | [목차](00_README.md) | [다음: 06. 모션 제어와 유휴 행동 정책 →](06_motion_and_idle_policy.md)
