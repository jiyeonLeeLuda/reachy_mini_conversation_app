[← 02. 진입점, 설정 및 수명주기](02_entrypoint_and_lifecycle.md) | [목차](00_README.md) | [다음: 04. 실시간 AI 대화 백엔드 3종 →](04_realtime_backends.md)

# 03. 오디오 스트리밍 파이프라인과 LocalStream 런타임 루프

## 이 문서에서 배우는 것
- `LocalStream`이 마이크 입력, AI 백엔드 수명주기, 스피커 출력을 어떤 3개의 비동기 루프로 연결하는지 이해한다.
- **웨이크 워드 리스너**가 왜 노이즈 게이트와 마이크 뮤트 **이전 단계**에서 원시(raw) 오디오를 받는지 파악한다.
- `AudioDeviceService`의 GStreamer 마이크 선택, 소프트웨어 노이즈 게이트, 피크 정규화 원리를 이해한다.
- GStreamer 1.28 playback segfault 회피(`pin_playback_mixer_caps`)와 XVF3800 오디오 튜닝(`apply_audio_startup_config`) 역할을 안다.

---

## 핵심 개념 & 큰 그림

### LocalStream 내부 데이터 흐름

```mermaid
flowchart LR
    Mic["마이크 소스\nAudioDeviceService 또는 robot.media"] -->|"16 kHz PCM"| Record["record_loop()"]
    Record -->|"원시 int16 (뮤트/게이트 전)"| Wake["WakeWordListener.feed()"]
    Record -->|"음소거 아니면"| Gate["노이즈 게이트\nprocess_noise_gate()"]
    Gate -->|"!is_gated"| Norm["정규화 (target_peak=0.70)\nnormalize_audio()"]
    Norm -->|"int16"| Recv["handler.receive((rate, pcm))"]
    Record -->|"15 Hz RMS"| UILevel1["JSON-RPC conversation.level (user)"]

    Emit["handler.emit()"] --> Play["play_loop()"]
    Play -->|"AdditionalOutputs"| Log["대화/도구 로그 출력"]
    Play -->|"float32 모노"| Speaker["robot.media.push_audio_sample()\n(+ 데몬 wobbler 연동)"]
    Play -->|"15 Hz RMS"| UILevel2["JSON-RPC conversation.level (assistant)"]
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `console.py` | `LocalStream`, `launch()`, `record_loop()`, `play_loop()`, `_run_handler_startup_loop()`, `clear_audio_queue()` | 오디오 I/O 루프, 백엔드 재시작/재시도, Barge-in, FastAPI & `/rpc` 호스팅 |
| `streaming.py` | `AsyncStreamHandler`, `AdditionalOutputs`, `audio_to_int16()`, `audio_to_float32()`, `normalize_audio_frame()` | 핸들러 기본 상태, 출력 메타데이터 래퍼, 오디오 타입/레벨 변환 |
| `audio_service.py` | `AudioDeviceService`, `list_devices()`, `select_device()`, `process_noise_gate()` | GStreamer 기반 OS별 마이크 열거·캡처, 소프트웨어 노이즈 게이트 |
| `audio/playback_pipeline.py` | `pin_playback_mixer_caps()` | SDK GStreamer `audiomixer` 출력 caps 고정 (크래시 워크어라운드) |
| `audio/startup_config.py` | `apply_audio_startup_config()`, `AUDIO_STARTUP_CONFIG` | Reachy Mini XVF3800 DSP 파라미터(AGC, NS 등) 초기 적용 |

---

## 동작 흐름 상세 해설

### 1. `LocalStream.launch()` 시작 시퀀스 (`console.py`)
`launch()`가 호출되면 먼저 다음 순서로 오디오와 이벤트 루프를 준비합니다.
1. `instance_path/.env`가 있으면 다시 로드하고, `_init_settings_ui_if_needed()`로 FastAPI 라우트와 `/rpc` JSON-RPC 서버를 마운트합니다.
2. Hugging Face 백엔드인데 접속 대상(`HF_REALTIME_WS_URL`)이 없으면 UI에서 입력될 때까지 `0.2s` 주기로 대기합니다.
3. **미디어 파이프라인 시작 전 보정**:
   - `pin_playback_mixer_caps(self._robot)` 호출 (반드시 `start_playing()` 전에 실행해야 `Gst.State.NULL` 상태에서 capsfilter를 삽입 가능).
   - `self._robot.media.start_recording()` & `self._robot.media.start_playing()` 시작.
4. `asyncio.run(runner())` 내부에서:
   - `self._asyncio_loop` 저장 및 `self._wake_listener._loop` 연결.
   - `_run_handler_startup_loop()` 태스크를 먼저 생성해 백엔드 연결을 시작.
   - `1초` 워밍업과 동시에 별도 스레드에서 `apply_audio_startup_config(self._robot)` 실행.
   - `record_loop()`와 `play_loop()` 태스크를 실행해 세 태스크를 `asyncio.gather`로 유지.

### 2. 백엔드 수명주기 관리 (`_run_handler_startup_loop`)
이 루프 덕분에 네트워크가 끊기거나 설정 UI에서 프로필/도구/백엔드를 바꿔도 앱 전체가 죽지 않습니다.
- **재시작 요청(`_restart_requested`)**: 기존 핸들러를 `shutdown()`하고 `_handler_factory`로 새 핸들러를 빌드(`_build_handler_for_current_backend`)한 뒤 옵저버와 `clear_audio_queue`를 다시 연결합니다.
- **로컬 슬립 대기 예외 처리**: `getattr(self.handler, "_local_standby", False)`가 `True`인 동안에는 핸들러의 `start_up()`이 정상 종료하더라도 `5.0초`(`BACKEND_RETRY_DELAY_SECONDS`) 재연결 대기나 자동 재연결을 하지 않고, `0.2초` 간격으로 플래그가 풀릴 때까지 폴링하다가 깨어나는 즉시 `start_up()`을 다시 실행합니다.
- **오류 발생 시**: `_backend_connection_state`를 `"disconnected"`로 기록(Settings UI는 계속 생존)하고 `5.0초` 후 재시도합니다.

### 3. `record_loop()`와 `AudioDeviceService`
`record_loop()`는 `robot.media.get_input_audio_samplerate()`로 입력 샘플레이트를 읽은 뒤 매 루프마다 다음 순서로 오디오를 처리합니다.
1. **캡처 소스 우선순위**: UI에서 커스텀 마이크를 선택했으면 `AudioDeviceService.get_audio_sample()`, 기본값(`"auto"`)이면 `None`을 반환하므로 `robot.media.get_audio_sample()`로 폴백합니다.
   - `AudioDeviceService`는 Windows(`wasapi2src`, loopback 제외), macOS(`osxaudiosrc`), Linux(`pulsesrc`, monitor 제외)를 지원하며 `16000 Hz`, `2채널`, `F32LE` GStreamer `appsink` 파이프라인을 구성합니다.
2. **웨이크 리스너 선공급**: `self._wake_listener.feed(input_sample_rate, audio_to_int16(audio_frame))`을 **노이즈 게이트와 `_mic_muted` 검사 전에** 호출합니다. 덕분에 앱에서 마이크가 뮤트되었거나 로봇이 수면 중일 때도 웨이크 워드를 들을 수 있습니다.
3. **노이즈 게이트 & 정규화**:
   - `_mic_muted`가 `False`일 때 `process_noise_gate()`를 거칩니다. RMS에 `6.0`을 곱한 레벨(UI 오디오 미터 `_LEVEL_GAIN = 6.0`과 1:1 일치)이 임계값 미만이고 홀드 타임(`0.35s`)이 지나면 무음(`is_gated=True`)으로 처리하고 업링크 전송을 생략합니다.
   - 통과한 오디오는 `normalize_audio_frame(..., target_peak=0.70)`으로 클리핑을 방지한 뒤 `int16`으로 변환해 `await self.handler.receive((input_sample_rate, audio_int16))`에 전달합니다.
4. **오브 레벨 전송**: `_emit_level("user", audio_frame, is_gated=is_gated)`가 최대 `15 Hz`(`1/15s`) 간격으로 `conversation.level` JSON-RPC 알림을 브로드캐스트합니다.

### 4. `play_loop()` 및 Barge-in(끼어들기)
- `play_loop()`는 `asyncio.wait_for(handler.emit(), timeout=0.5)`로 백엔드 출력을 가져옵니다.
- `AdditionalOutputs`면 로그를 남기고(최대 500자 절단), `(rate, audio_data)` 튜플이면 2D 채널을 모노로 축소한 뒤 `audio_to_float32()`로 변환해 `self._robot.media.push_audio_sample(audio_frame)`에 밀어 넣습니다.
- **왜 `push_audio_sample`를 직접 쓰는가?**: 데몬 측 헤드 워블러(`enable_wobbling`)가 이 미디어 파이프라인을 탭(tap)해서 AI 음성에 맞춰 고개를 자연스럽게 흔들기 때문입니다.
- **끼어들기(`clear_audio_queue`)**: `conversation.interrupt`나 Gemini의 `sc.interrupted`가 발생하면 `robot.media.audio.clear_player()`(구형 SDK는 `clear_output_buffer()`)로 하드웨어 재생 버퍼를 비우고, `_drain_output_queue()`로 `handler.output_queue`를 **큐 객체 교체 없이 in-place로** 비웁니다(`emit()`이 같은 큐 인스턴스를 `await` 중이기 때문).

### 5. 하드웨어/SDK 오디오 보정 모듈 (`audio/`)
- **`playback_pipeline.py` (`pin_playback_mixer_caps`)**: SDK 재생 파이프라인의 `audiomixer`는 입력이 `F32LE`이지만 출력 caps가 비어 있어, 시뮬레이터의 48 kHz S16LE 스피커 같은 장치에 연결할 때 GStreamer 1.28에서 간헐적 NULL 역참조 segfault가 발생했습니다. 이를 막기 위해 `audiomixer` 바로 뒤에 `audio/x-raw,format=F32LE,channels=...,rate=...,layout=interleaved` `capsfilter`를 끼워 넣어 변환을 다운스트림 `audioconvert`/`audioresample`로 넘깁니다.
- **`startup_config.py` (`apply_audio_startup_config`)**: Reachy Mini 내장 XVF3800 오디오 프로세서에 `PP_AGCMAXGAIN=10.0`, `PP_MIN_NS=0.8`, `PP_MIN_NN=0.8`, `PP_GAMMA_E=0.5`, `PP_GAMMA_ETAIL=0.5`, `PP_NLATTENONOFF=0`, `PP_MGSCALE=4.0 1.0 1.0` 파라미터를 적용합니다.

---

## 핵심 포인트 / 주의사항
1. **레이턴시와 `play_loop`의 튜플 처리**: `console.py`의 `play_loop`는 `handler.emit()`이 반환한 `(rate, audio_data)`에서 **`rate`를 무시하고** `push_audio_sample`에 바로 넘깁니다. 따라서 모델 출력이 24 kHz인 `OpenAIRealtimeHandler`와 `GeminiRealtimeHandler`는 반드시 `emit()` 내부에서 장치 출력 샘플레이트로 리샘플링해야 음성이 느리게 재생되지 않습니다.
2. **큐 객체 교체 금지**: `_drain_output_queue()`에서 `self.output_queue = asyncio.Queue()`처럼 새 객체를 할당하면 이미 `wait_for_item(self.output_queue)`를 대기 중인 코루틴이 영원히 깨어나지 못합니다. 반드시 `get_nowait()` 루프로 비워야 합니다.
3. **JSON-RPC `/rpc`와 UI 생존성**: 백엔드 API 키가 없거나 연결이 끊어져도 `_run_handler_startup_loop`가 예외를 잡고 계속 재시도하므로, 웹 UI(`:7860`)에 접속해 설정을 고칠 수 있습니다.

---

## 학습 체크포인트
1. `record_loop()`에서 `self._wake_listener.feed(...)`가 `if not self._mic_muted:`와 `process_noise_gate()`보다 먼저 호출되는 이유는 무엇일까요?
2. `pin_playback_mixer_caps()`가 반드시 `self._robot.media.start_playing()` 이전에 호출되어야 하는 이유는 무엇인가요?
3. `OpenAIRealtimeHandler`와 `GeminiRealtimeHandler`가 `console.py`를 수정하지 않고도 스피커 샘플레이트 불일치 문제를 해결한 위치는 어디인가요?

[← 02. 진입점, 설정 및 수명주기](02_entrypoint_and_lifecycle.md) | [목차](00_README.md) | [다음: 04. 실시간 AI 대화 백엔드 3종 →](04_realtime_backends.md)
