# CoreS3 원격 바디 소개와 이번 주 측정 결과

이 문서는 리치미니 대화 앱의 **대화 기능만** M5Stack CoreS3로 옮겨 본 실험을 소개합니다.
Gemini Live 백엔드를 쓰는 팀원을 위해, 이번 주에 로그와 귀로 확인한 내용을 함께 정리했습니다.

> 이 문서는 **소개와 측정 결과 공유용**입니다. CoreS3 펌웨어는 [공개 저장소](https://github.com/jiyeonLeeLuda/reachy-mini-cores3)에 있고,
> 대화 앱 쪽 `/body` 서버 코드는 아직 upstream에 없습니다(4절 참고).

---

## 1. 소개 — 왜 만들었나

- 지난주 메타 발표에서 나온 디바이스 참(charm)을 보고 "M5Stack CoreS3(ESP32)로 나도 만들 수 있겠다"는 생각이 들었습니다.
- 그래서 리치미니 대화 앱에서 **대화 기능만** CoreS3로 옮겨 봤습니다.
- 로봇은 없습니다. CoreS3가 **마이크·스피커·얼굴 화면** 역할을 합니다.
- 대화 앱(맥)과 Gemini 쪽은 기존 코드를 그대로 씁니다.

![책상 위의 CoreS3. 얼굴 화면 아래에 "연결됨 · 듣는 중"이 표시돼 있다](assets/cores3-remote-body.jpg)

*CoreS3가 대화 앱(맥)에 연결되어 듣고 있는 상태.*

---

## 2. 구조

### 2.1 무엇을 떼어 냈나

기존 리치미니에서 **소리의 입구와 출구(마이크·스피커)만** CoreS3로 옮겼습니다.
대화의 판단은 전부 맥의 대화 앱에 그대로 남고, 로봇 몸이 하던 일은 꺼집니다.

```mermaid
flowchart LR
    subgraph Body["CoreS3로 옮긴 것"]
        Mic["마이크 입력"]
        Spk["스피커 출력"]
        NewUI["새로 생긴 것:<br/>얼굴 화면 · 듣기 스위치<br/>볼륨 · 알림음"]
    end
    subgraph Mac["대화 앱(맥)에 그대로 남은 것"]
        Wake["웨이크 워드"]
        Handler["Gemini 세션<br/>(GeminiRealtimeHandler)"]
        Tools["도구<br/>(기억 · gbrain · 일정 · 뽀모도로)"]
        State["슬립 / 웨이크 상태"]
    end
    subgraph Off["로봇이 없어서 꺼진 것 (--no-robot)"]
        Motion["머리 · 안테나 모션<br/>(MovementManager)"]
        Vision["카메라 · 얼굴 추적"]
        DoA["음원 방향(DoA)"]
    end
    Body <-->|"WebSocket /body"| Mac
    Mac <-->|"WebSocket Live API"| Gemini["Gemini"]
```

| 기능 | 기존 리치미니 | CoreS3 구성 |
| :--- | :--- | :--- |
| 마이크 · 스피커 | 로봇 (`robot.media`) | **CoreS3** (`/body`로 오디오 전달) |
| 얼굴 표정 | 없음 (머리·안테나 모션으로 표현) | **CoreS3 화면** (상태 얼굴) |
| 웨이크 워드 · Gemini 세션 · 도구 · 상태 | 대화 앱 | **대화 앱 그대로** |
| 머리 · 안테나 모션 | MovementManager → 로봇 SDK | 꺼짐 (빈 로봇 객체로 대체) |
| 카메라 · DoA | 로봇 센서 | 꺼짐 |

### 2.2 연결 그림

```mermaid
flowchart LR
    User["사용자"] <-->|"말하기 / 듣기"| CoreS3["CoreS3<br/>마이크 · 스피커 · 얼굴 화면"]
    CoreS3 <-->|"WebSocket /body<br/>(PCM 오디오 + 상태 메시지)"| App["대화 앱(맥)<br/>--no-robot<br/>REACHY_MINI_AUDIO_PATH=remote_body"]
    App <-->|"WebSocket<br/>(Gemini Live API)"| Gemini["Gemini"]
    App --> Wake["웨이크 워드 판단<br/>(맥에서)"]
```

- 대화 앱(맥)이 **두 웹소켓 사이를 중계하는 중심**입니다.
- 한쪽은 CoreS3와 잇는 `/body`, 다른 쪽은 Gemini Live API입니다.

### 2.3 팀 Study 그림과 비교

[Study/01 3절](../Study/01_architecture_overview.md)의 전체 컴포넌트 그림과 비교하면 이해가 쉽습니다.

| 위치 | Study/01 그림 (로봇 있음) | 이번 구조 (CoreS3) |
| :--- | :--- | :--- |
| 마이크 입력 | `AudioDeviceService / robot.media` (AudioIn) | CoreS3 → `/body` |
| 스피커 출력 | 로봇 SDK | `/body` → CoreS3 |
| Handler ↔ Gemini | WebSocket / Live API (60줄) | **그대로** |
| 로봇 모션 | MovementManager | 없음 (`--no-robot`) |

즉, `/body`가 그림의 AudioIn/출력 자리를 대신합니다. Gemini 쪽 연결은 바뀌지 않습니다.

### 2.4 설계 사실

| 항목 | 내용 |
| :--- | :--- |
| 앱 실행 | `--no-robot` |
| 오디오 경로 설정 | `REACHY_MINI_AUDIO_PATH=remote_body` |
| 프로필 | `deskmate_ko_voice` |
| 웨이크 워드 | 맥(앱)에서 판단 |
| 반이중 (half-duplex) | CoreS3는 마이크와 스피커를 동시에 못 씁니다. 하드웨어 조건입니다. |
| 듣기 스위치 | 더블 탭으로 켜고 끕니다. OFF면 마이크 소리를 **아예 보내지 않습니다**. |
| 접속 방식 | CoreS3는 고정 IP(`<맥 IP>`)로 맥에 접속합니다. Moddable에 `.local` 조회가 없기 때문입니다. |
| 펌웨어 | Moddable SDK, JavaScript |

`hello` 메시지의 선택 필드:

| 필드 | 값 | CoreS3 설정 |
| :--- | :--- | :--- |
| `play_rate` | 16000 \| 24000 \| 48000 | 24000 (Gemini 출력과 같아서 리샘플링 없음) |
| `play_highpass_hz` | 고역 필터 차단 주파수(Hz) | 250 |

---

## 3. 동작하는 것 (12-06~07 실기 확인)

| 기능 | 상태 |
| :--- | :--- |
| CoreS3로 첫 대화 | 성공 |
| 슬립 / 웨이크 | 동작 |
| gbrain 기억 조회 | 동작 |
| 볼륨 (길게 누르기) | 동작 |
| 상태 얼굴 | 깜빡임, 시선, 말하는 입, 자는 얼굴 |

- 상태 얼굴은 stack-chan 얼굴을 JavaScript로 포팅한 것입니다. (stack-chan, Apache-2.0 크레딧)

![CoreS3 얼굴이 눈을 감았다가 다시 뜨는 모습](assets/cores3-sleep.gif)

*CoreS3의 상태 얼굴: 잠드는 얼굴(눈 감음)과 깨어 있는 얼굴. 16초 영상을 GIF로 줄였습니다.*

---

## 4. 현재 상태 — 코드는 아직 어디에 있나

- **앱 쪽 코드**는 작성자의 로컬 브랜치에만 있습니다. upstream에는 아직 없습니다.
  - 로컬 MCP 서버 PR #14가 머지된 뒤, `dev/gemini` 기준으로 PR을 올릴 예정입니다.
- **펌웨어 저장소**는 공개했습니다: [jiyeonLeeLuda/reachy-mini-cores3](https://github.com/jiyeonLeeLuda/reachy-mini-cores3) (Apache-2.0)
  - CoreS3 펌웨어(Moddable JS), 맥에서 도는 가짜 몸체(Node.js), 마이크 실험 도구가 들어 있습니다.
- 앱 쪽 `/body` 서버가 아직 없어서, 펌웨어만으로는 대화가 되지 않습니다. 이 문서는 **소개와 측정 결과 공유용**입니다.

---

## 5. 이번 주 배운 것 1 — Gemini Live는 조용하면 약 2분 뒤 세션을 닫는다

### 5.1 로그 증거 (2026-12-11)

| 시각 | 일어난 일 |
| :--- | :--- |
| 09:50:20 | 듣기 스위치 OFF |
| 09:52:20 | `Gemini Live session ended (attempt 1/5): APIError: 1008 None. Session closed due to client inactivity.` → `Reconnecting in 1.3 s...` |
| 09:54:22 | 같은 종료 (2/5) |
| 09:56:25 | (3/5) |
| 09:58:30 | (4/5) |
| 10:00:38 | (5/5) |
| 10:02:44 | (1/5) — 다시 1부터 |
| 10:04:46 | (2/5) |
| 10:06:49 | (3/5) |
| 10:08:54 | (4/5) |

간격이 거의 정확히 **2분**입니다.

### 5.2 해석

1. 듣기 OFF → CoreS3가 소리를 안 보냅니다.
2. 앱도 Gemini에 보낼 오디오가 없습니다.
3. 약 2분 뒤 Gemini가 **1008 (client inactivity)** 로 세션을 닫습니다.
4. 앱의 재연결 코드가 다시 붙입니다. (`RECONNECT_MAX_ATTEMPTS=5`, 지수 백오프. Gemini 백엔드 첫 커밋부터 있던 코드입니다. [Study/04 121줄](../Study/04_realtime_backends.md))
5. 여전히 조용하니 또 2분 뒤 닫힙니다. 이것이 반복됩니다.

- 여기서 **"client"는 사람이 아니라 대화 앱**입니다.
- **팀원 시사점**: 어떤 경로든 앱이 Gemini에 오디오를 안 보내는 시간이 2분쯤 되면 세션이 닫힐 수 있습니다.

### 5.3 솔직하게 — 아직 모르는 것

- 처음 관찰한 "10~17분마다 끊김"은 리듬이 다릅니다. **다른 현상**으로 봅니다.
- 원인은 아직 모릅니다. 예전 기록에는 1006이 찍혀 있었습니다.
- 이번 판정은 **2분 끊김**으로만 좁혔습니다.

---

## 6. 이번 주 배운 것 2 — 끊김을 진단한 방법

### 6.1 로그를 파일로 남기기

- 앱 로그는 파일로 남지 않고 터미널에만 찍힙니다.
- 실행 명령 끝에 `2>&1 | tee <로그 파일>`을 붙이면 화면과 파일에 함께 남습니다.

### 6.2 WebSocket close code 읽기

| 코드 | 뜻 |
| :--- | :--- |
| 1000 | 정상 종료 |
| 1006 | 인사(close 프레임) 없이 비정상 종료 |
| 1008 | 정책 위반 — **이유 문장을 같이 읽을 것** |
| 1011 | 서버 오류 |

### 6.3 "끊긴다"를 가설로 쪼개기

가설마다 **증거를 먼저 정하고** 로그를 봤습니다.

| 가설 | 미리 정한 증거 | 결과 |
| :--- | :--- | :--- |
| A. Gemini 세션 종료 | 앱 로그에 세션 종료가 찍힘 | **맞음** |
| B. 슬립 | CoreS3 얼굴이 자는 표정 | 아님 (얼굴 무표정) |
| C. CoreS3 네트워크 | 앱에서 CoreS3 연결 끊김 | 아님 (연결 유지) |

### 6.4 예상과 실제가 다를 때

- 예상은 1006이었는데 실제는 1008이었습니다.
- "권한 문제라면 왜 처음부터가 아니라 이제 와서?"라는 모순이 생겼습니다.
- 이 모순 덕분에 이유 문장(`client inactivity`)을 다시 읽게 됐습니다.

---

## 7. 이번 주 배운 것 3 — CoreS3 스피커가 찢어진 이유

### 7.1 원인

1. Moddable CoreS3 타깃의 audioOut 설정에 `format_i2s: 1`이 없습니다.
2. 그래서 ESP32는 **left-justified** 형식으로 보냅니다.
3. 앰프 칩 AW88298은 **Philips I2S** 형식으로 읽습니다.
4. 샘플이 1비트 밀려서 **2배(+6 dB)** 로 읽힙니다.
5. |x| > 16384(−6 dBFS)인 샘플은 16비트 범위(−32768~+32767)를 넘습니다.
6. 이때 **정수 오버플로(랩어라운드)** 가 납니다. 예: 20000 × 2 = 40000 → −25536.

- 앰프 볼륨은 그 뒤 단계라서 볼륨으로는 못 고칩니다.

### 7.2 클리핑 vs 오버플로

| 구분 | 클리핑 | 오버플로 (랩어라운드) |
| :--- | :--- | :--- |
| 넘친 샘플 | 최댓값에 붙어 평평해짐 | 부호가 바뀌어 반대쪽으로 튐 |
| 파형 | 이어짐 (모서리가 잘림) | 끊김 |
| 들리는 소리 | 뭉개짐 | **찢어짐** |

### 7.3 해결

`manifest.json`에 다음 설정을 넣었습니다.

```json
{
  "platforms": {
    "esp32": {
      "defines": {
        "audioOut": { "i2s": { "format_i2s": 1 } }
      }
    }
  }
}
```

- 처음 추측한 "저음/스피커 문제"는 틀렸습니다.
- 고쳐졌는지는 **사람 귀로** 판정했습니다.
- 고역 필터 0 Hz vs 250 Hz도 귀로 비교해서 250을 골랐습니다.

### 7.4 로그 숫자 읽는 법

```text
answer levels: ... peak 32768 (0.0 dBFS), RMS -17.2 dBFS, 1 samples (0.00%) at |x| >= 32000, 1 clipped
```

| 숫자 | 뜻 |
| :--- | :--- |
| 32000 | 앱의 경고선 |
| peak 32768 | −32768 샘플의 크기 |
| 0 dBFS | 꽉 참 |
| −6 dBFS | 절반 |

- 고역 필터를 거친 뒤에는 여유(headroom)가 없습니다. 소리가 이상하면 이 로그부터 보세요.

---

## 8. 열린 질문

| 질문 | 메모 / 다음 행동 |
| :--- | :--- |
| 듣기 ON 상태의 10~17분 끊김 원인은? | 듣기를 켠 채 30~40분 로그 수집 |
| CoreS3의 "삐빅"은 재연결 알림음일까? | 2분 간격과 맞아 보임. 펌웨어 `main.js`의 `playChime` 확인 |
| attempt가 5회 뒤 다시 1부터 시작하는 이유는? | [Study/04 121줄](../Study/04_realtime_backends.md) 재연결 정책 확인 |
| 무료 등급과 관계가 있나? | 미확인 |
| 집 밖(휴대폰 핫스팟)에서도 쓸 수 있을까? | 지금은 같은 홈 네트워크에서만 됩니다. CoreS3에는 Tailscale 클라이언트가 없으므로, Tailscale Funnel로 맥의 `/body`를 `wss://` 공개 주소로 여는 방법을 실험할 예정. CoreS3(Moddable)가 TLS로 오디오 스트림을 버티는지가 관건 |

---

## 9. 함께 읽을 팀 Study 문서

| 문서 | 볼 곳 | 이유 |
| :--- | :--- | :--- |
| [01 전체 아키텍처](../Study/01_architecture_overview.md) | 3절, 60줄 | AudioIn 자리와 Handler ↔ Gemini 연결 |
| [03 로컬 스트림과 오디오](../Study/03_local_stream_and_audio.md) | 64줄 | 로컬 슬립 대기 중 재연결을 하지 않는 처리 |
| [04 실시간 백엔드](../Study/04_realtime_backends.md) | 69줄, 121줄 | Gemini 슬립 대기 방식, 재연결 정책 |
