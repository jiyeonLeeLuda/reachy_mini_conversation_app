[← 03. 오디오 파이프라인과 LocalStream](03_local_stream_and_audio.md) | [목차](00_README.md) | [다음: 05. 웨이크 워드와 음원 방향(DoA) →](05_wake_word_and_doa.md)

# 04. 실시간 AI 대화 백엔드 3종 비교 및 구조

## 이 문서에서 배우는 것
- 세 가지 백엔드가 공유하는 `ConversationHandler` 추상 계약을 이해한다.
- `HuggingFaceRealtimeHandler`의 **응답 직렬화 워커(`_response_sender_loop`)**, Whisper 환각 필터, 병렬 도구 배치를 파악한다.
- `OpenAIRealtimeHandler`가 상속을 통해 **24 kHz 양방향 리샘플링**과 **전사 전용 스탠바이**를 얹는 방식을 이해한다.
- `GeminiRealtimeHandler`가 **직접 구현(`ConversationHandler`)**을 택한 이유와 턴 경계 재진입·로컬 스탠바이 데드락 회피 설계를 배운다.

---

## 핵심 개념 & 큰 그림

### 클래스 계층과 프로토콜 분기

```mermaid
classDiagram
    class AsyncStreamHandler {
        +_clear_queue
    }
    class ConversationHandler {
        <<abstract>>
        +IDLE_BEHAVIOR_THRESHOLD_S = 180.0
        +emit()
        +send_idle_signal()
        +start_up()*
        +shutdown()*
        +receive()*
        +apply_personality()*
        +say()*
    }
    class HuggingFaceRealtimeHandler {
        +SAMPLE_RATE = 16000
        +_response_sender_loop()
        +_handle_tool_result()
    }
    class OpenAIRealtimeHandler {
        +SAMPLE_RATE = 24000
        +enter_standby()
        +wake_from_standby()
        +resample_pcm()
    }
    class GeminiRealtimeHandler {
        +SAMPLE_RATE = 16000
        +_receive_loop()
        +enter_local_standby()
        +exit_local_standby()
    }

    AsyncStreamHandler <|-- ConversationHandler
    ConversationHandler <|-- HuggingFaceRealtimeHandler
    HuggingFaceRealtimeHandler <|-- OpenAIRealtimeHandler
    ConversationHandler <|-- GeminiRealtimeHandler
```

---

## 3종 백엔드 상세 비교표

| 항목 | HuggingFace (`huggingface_realtime.py`) | OpenAI (`openai_realtime.py`) | Gemini Live (`gemini_realtime.py`) |
| :--- | :--- | :--- | :--- |
| **기반 클래스** | `ConversationHandler` | `HuggingFaceRealtimeHandler` 상속 | `ConversationHandler` 직접 구현 |
| **SDK / 프로토콜** | `AsyncOpenAI` Realtime WS (Deployed 프록시 또는 Local WS) | `AsyncOpenAI` (`wss://api.openai.com/v1/realtime`) | `google-genai` `client.aio.live.connect` |
| **입력 오디오** | 네이티브 `16 kHz` PCM (`rate=None`) | `24 kHz` PCM (`resample_pcm` 선형 보간) | `16 kHz` PCM (`audio/pcm;rate=16000` Blob) |
| **출력 오디오** | 네이티브 `16 kHz` | `24 kHz` -> `emit()`에서 장치 출력률로 다운샘플 | `24 kHz` -> `emit()`에서 장치 출력률로 다운샘플 |
| **보이스 카탈로그** | `HF_AVAILABLE_VOICES` (Qwen3-TTS: `Aiden`, `Sohee` 등 9종) | `OPENAI_AVAILABLE_VOICES` (`marin`, `cedar` 등 10종) | `GEMINI_AVAILABLE_VOICES` (`Kore`, `Puck` 등 8종) |
| **실행 중 보이스 변경** | `session.update()`로 즉시 반영 시도 | 오디오 출력 후 변경 거부 -> `_restart_session()` 재연결 | 연결 시 고정 -> `_restart_session()` 재연결 |
| **슬립 대기 방식** | 미구현 (레거시 앱 종료) | `ServerVad(create_response=False)` 전사 전용 세션 유지 | 세션 종료(`_local_standby=True`) + `WakeWordListener` |
| **도구 스펙 변환** | `to_realtime_tools_config()` | 부모 상속 | `tool_specs_to_gemini()` (JSON Schema allowlist 필터) |

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `conversation_handler.py` | `ConversationHandler`, `emit()`, `_mark_activity()`, `_emit_transcript()` | 백엔드 공통 추상 계약, 180초 유휴 트리거, 활동/전사 옵저버 |
| `huggingface_realtime.py` | `HuggingFaceRealtimeHandler`, `is_hallucinated_transcript()`, `_response_sender_loop()` | OpenAI 호환 Realtime 루프, 응답 직렬화, 도구 배치 및 카메라 이미지 첨부 |
| `openai_realtime.py` | `OpenAIRealtimeHandler`, `resample_pcm()`, `enter_standby()`, `wake_from_standby()` | 24 kHz 리샘플링(3-tap LPF), STT 기반 슬립 대기 상태 머신 |
| `gemini_realtime.py` | `GeminiRealtimeHandler`, `tool_specs_to_gemini()`, `_receive_loop()`, `enter_local_standby()` | Gemini Live 세션, 턴 경계 재진입, 병렬 `FunctionResponse` 배치 |

---

## 동작 흐름 상세 해설

### 1. `ConversationHandler` 공통 계약 (`conversation_handler.py`)
- `LocalStream`은 구체적인 백엔드 클래스를 몰라도 `ConversationHandler` 메서드(`start_up`, `shutdown`, `receive`, `emit`, `apply_personality`, `say` 등)만 호출합니다.
- **공통 유휴 정책 트리거**: `emit()`가 호출될 때마다 `last_activity_time`과 `last_idle_behavior_time`을 확인해 `IDLE_BEHAVIOR_THRESHOLD_S = 180.0`초가 지나고 `_idle_behavior_ready()` 및 `movement_manager.is_idle()`이 참이면 `send_idle_signal()`을 실행합니다.
- **옵저버**: `_activity_observer`와 `_transcript_observer`를 통해 `LocalStream`이 JSON-RPC(`conversation.activity`, `conversation.turn`, `conversation.transcript`) 알림을 웹 UI로 푸시합니다.

### 2. `HuggingFaceRealtimeHandler` 핵심 메커니즘 (`huggingface_realtime.py`)
1. **클라이언트 연결 (`_build_realtime_client`)**:
   - `HF_REALTIME_CONNECTION_MODE=deployed`면 프록시 URL(`HF_REALTIME_SESSION_PROXY_URL`)에 `POST`로 세션(`connect_url`)을 할당받습니다(데몬 `hardware_id` 및 `HF_TOKEN` 전달).
   - `local` 모드면 `HF_REALTIME_WS_URL`로 직접 연결합니다.
2. **응답 직렬화 워커 (`_response_sender_loop`)**:
   - Realtime API는 동시에 하나의 활성 응답(`response.create`)만 허용합니다.
   - `_safe_response_create()`는 `_pending_responses` 큐에 요청을 넣기만 하고 즉시 반환하며, 전용 워커가 `_response_done_event` → `response.create()` → `response.created`/거절 대기 → `response.done` 대기를 순서대로 수행합니다. `conversation_already_has_active_response` 거절 시 최대 `5`회(`0.5s` 간격) 재시도합니다.
3. **한국어 Whisper 환각 필터 (`is_hallucinated_transcript`)**:
   - 무음·배경 잡음에서 자주 나오는 한국어 환각 문자열(`"mbc뉴스"`, `"시청해주셔서감사"`, `"구독과좋아요"`, `"이덕영입니다"`, `"먹방끝"` 등)을 정규화 비교로 걸러내 로봇이 혼잣말에 대답하지 않게 합니다.
4. **도구 결과 및 카메라 이미지 처리 (`_handle_tool_result`)**:
   - `_in_flight_tool_calls` 세트로 병렬 도구 호출을 추적해 **모든 도구가 끝난 뒤** 한 번만 `_safe_response_create()`를 호출합니다.
   - `camera` 도구가 반환한 `b64_im`은 JSON tool output에서 제거(`image_attached: true`)한 뒤, 별도의 `input_image` 유저 메시지 아이템으로 대화에 첨부합니다.
   - `tool.needs_response`가 `False`인 도구(예: `dance`, `move_head`, `go_to_sleep`)는 에러가 아닌 한 후속 발화(`response.create`)를 생략합니다.

### 3. `OpenAIRealtimeHandler` 확장 포인트 (`openai_realtime.py`)
- **24 kHz 리샘플링 (`resample_pcm`)**: 마이크(보통 16 kHz)는 `receive()`에서 24 kHz로 업샘플링하고, 모델 출력(24 kHz)은 `emit()`에서 스피커 출력률(`_get_output_sample_rate()`)로 다운샘플링합니다. 다운샘플링 전에는 앨리어싱을 줄이기 위해 3-tap binomial 저역통과 필터(`_ANTI_ALIAS_KERNEL = [0.25, 0.5, 0.25]`)를 거칩니다.
- **세션 유지 스탠바이**: `enter_standby()` 시 `ServerVad(create_response=False)`로 전환해 모델이 자동 응답하지 않고 사용자 음성의 전사(`conversation.item.input_audio_transcription.completed`)만 받도록 바꿉니다.

### 4. `GeminiRealtimeHandler` 직접 구현 포인트 (`gemini_realtime.py`)
- **세션 설정 (`_run_live_session`)**: `Modality.AUDIO`, 입출력 전사 활성화, `ContextWindowCompressionConfig(sliding_window=SlidingWindow())`를 설정합니다(빈 compression config는 코드 `1007` 오류 유발).
- **도구 스키마 변환 (`tool_specs_to_gemini`)**: Gemini `FunctionDeclaration`이 지원하지 않는 JSON Schema 키(`default`, `additionalProperties` 등)를 `_ALLOWED_SCHEMA_KEYS`(`type`, `description`, `enum`, `properties`, `required`, `items`) 기준으로 재귀 제거합니다.
- **턴 경계 재진입 (`_receive_loop`)**: `google-genai` SDK의 `async for message in session.receive():` 제너레이터는 세션 종료가 아니라 **매 턴(turn)이 끝날 때마다** 소진됩니다. 따라서 `while True:` 바깥 루프로 `session.receive()`를 재진입하고, 1턴에서 메시지를 전혀 받지 못한 경우(`not yielded`)에만 스트림 종료로 판단합니다.
- **병렬 도구 일괄 응답 (`_handle_tool_result`)**: Gemini Live는 한 `LiveServerToolCall`에 담긴 여러 `function_calls`에 대해 모든 `FunctionResponse`를 **한 번의 `send_tool_response()` 호출**로 묶어 보내야 모델이 다시 말합니다.
- **로컬 스탠바이 데드락 방지 (`request_local_standby` / `enter_local_standby`)**: `go_to_sleep` 도구가 실행되는 도중에 스탠바이로 진입하면 `_run_live_session`의 `finally`가 `tool_manager.shutdown()`을 호출해 `go_to_sleep` 완료를 기다리고, 반대로 `go_to_sleep`이 스탠바이 완료를 기다리면 **상호 데드락**이 발생합니다. 이를 피하기 위해 `request_local_standby()`는 `run_coroutine_threadsafe`로 예약만 하고 즉시 반환(fire-and-forget)하며, `enter_local_standby()`도 `self._receive_task.cancel()` 후 `await`하지 않습니다.

---

## 핵심 포인트 / 주의사항
- **세션 재연결 시 인사말 중복 방지**: `_startup_greeting_sent`는 세션이 아니라 핸들러 인스턴스 수준 플래그이므로 네트워크 재접속 시 인사를 반복하지 않습니다. 단, 로컬 웨이크워드로 깨어날 때(`exit_local_standby`)는 다시 인사하도록 `False`로 리셋합니다.
- **연결 재시도 정책**: `HuggingFaceRealtimeHandler`는 `max_attempts = 3`, `GeminiRealtimeHandler`는 `RECONNECT_MAX_ATTEMPTS = 5`로 지수 백오프 + 지터 재연결을 수행합니다. 단 `self._local_standby`가 `True`일 때는 의도적 종료이므로 재연결하지 않습니다.

---

## 학습 체크포인트
1. `HuggingFaceRealtimeHandler`에서 `_response_sender_loop`가 별도 태스크로 존재해야 하는 이유는 무엇인가요?
2. `GeminiRealtimeHandler._receive_loop()`에서 `async for message in session.receive()`를 `while True:`로 감싼 이유는 무엇인가요?
3. `GeminiRealtimeHandler.request_local_standby()`가 `future.result()`로 기다리지 않고 fire-and-forget 방식으로 동작해야 하는 이유는 무엇인가요?

[← 03. 오디오 파이프라인과 LocalStream](03_local_stream_and_audio.md) | [목차](00_README.md) | [다음: 05. 웨이크 워드와 음원 방향(DoA) →](05_wake_word_and_doa.md)
