[← 07. LLM 도구, 백그라운드 작업 및 MCP](07_tools_and_mcp.md) | [목차](00_README.md) | [다음: 09. 페르소나 프로필과 프롬프트 조합 →](09_personalities_and_prompts.md)

# 08. 비전(3D 안면인식·YOLOv8), 장기 기억 및 구글 캘린더 연동

## 이 문서에서 배우는 것
- `CameraService`가 **USB 웹캠 → 실물 로봇 카메라 → 시뮬레이터 HUD 폴백**을 단일 인터페이스로 추상화하는 구조를 이해한다.
- `Face3DDetector`가 2D 얼굴 랜드마크와 핀홀 카메라 기하학으로 **3D 로봇 좌표 및 시선(`look_at`)**을 추정하는 원리를 배운다.
- `YOLODetector`의 지연 로딩, 한국어 COCO 클래스 번역, 그리고 `camera`/`detect_face`/`detect_objects`/`head_tracking`의 역할 차이를 구분한다.
- `memory.py`의 원자적 JSON 저장과 `GoogleCalendarService`의 OAuth 2.0 인증 + 시연용 기본 일정 폴백 구조를 파악한다.

---

## 핵심 개념 & 큰 그림

### 비전 · 기억 · 일정 서브시스템 구조

```mermaid
flowchart LR
    subgraph Vision["비전 파이프라인"]
        Cam["CameraService\n(USB 0/1 -> robot -> sim HUD)"] -->|"JPEG"| CamTool["camera 도구\n(LLM 이미지 입력)"]
        Cam -->|"BGR Frame"| Face3D["Face3DDetector\n(IPD 0.063m + Face 0.14m)"]
        Face3D -->|"3D (x,y,z)"| FaceTool["detect_face 도구\n(look_at_world_pose -> GotoQueueMove)"]
        Cam -->|"BGR Frame"| YOLO["YOLODetector\n(yolov8n.pt + COCO 한국어)"]
        YOLO --> ObjTool["detect_objects 도구"]
    end

    subgraph Memory["장기 기억"]
        Rem["remember / forget 도구"] --> MemStore["memory.v1.json\n(최대 60개, 280자, 원자적 쓰기)"]
        MemStore -->|"format_memory_for_prompt()"| Prompt["세션 시스템 프롬프트 주입"]
    end

    subgraph Calendar["구글 캘린더"]
        UI["웹 UI OAuth 팝업 / .env"] --> CalSvc["GoogleCalendarService\n(.google_token.json)"]
        CalSvc -->|"미인증/만료 시 폴백"| DefSched["DEFAULT_SCHEDULE_EVENTS"]
        CalSvc --> SchedTool["get_schedule 도구"]
    end
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `camera_service.py` | `CameraService`, `get_frame_bgr()`, `get_frame_jpeg()`, `_generate_simulated_frame()` | 다중 카메라 소스 선택, 실패 장치 10초 쿨다운, 시뮬레이터 POV 프레임 생성 |
| `vision_config.py` | `VisionConfig`, `CONFIG_PATH` (`.vision_settings.json`) | 등록 사용자 이름/설명, 얼굴인식/자동시선/YOLO/카메라 소스 영속 설정 |
| `vision/face_detector_3d.py` | `Face3DDetector`, `Face3DCoordinates`, `NOMINAL_IPD_METERS` | 2D 얼굴 랜드마크 → 핀홀 카메라 3D 좌표 `(x, y, z)` 및 방위각/고도각 계산 |
| `vision/yolo_detector.py` | `YOLODetector`, `DetectedObject`, `COCO_KO_TRANSLATIONS` | `ultralytics` YOLOv8n 지연 로딩, COCO 80종 한국어 번역 |
| `tools/camera.py`, `detect_face.py`, `detect_objects.py`, `head_tracking.py` | `Camera`, `DetectFace`, `DetectObjects`, `HeadTracking` | 용도별 비전 LLM 도구 4종 |
| `memory.py`, `tools/remember.py`, `tools/forget.py` | `MemoryFact`, `add_memory_fact()`, `forget_memory_fact()`, `format_memory_for_prompt()` | 인스턴스별 장기 기억 저장/검색 삭제 및 프롬프트 주입 |
| `calendar_service.py`, `tools/get_schedule.py` | `GoogleCalendarService`, `DEFAULT_SCHEDULE_EVENTS`, `GetSchedule` | OAuth 2.0 인증, 오늘/내일/특정 날짜 일정 조회, 기본 일정 폴백 |

---

## 동작 흐름 상세 해설

### 1. 카메라 & 비전 4종 도구의 역할 분담
1. **`CameraService` (`camera_service.py`)**:
   - `"auto"` 모드에서는 USB 웹캠(`0`, `1` — Windows에서는 `CAP_DSHOW` 우선) → 실물 로봇 카메라(`robot.media.get_frame()`) → 640×480 HUD 오버레이 시뮬레이션 프레임(`_generate_simulated_frame`) 순서로 프레임을 획득합니다.
   - 실패한 USB 인덱스는 `_failed_devices`에 기록해 `10~15초`간 재탐색을 건너뛰어 루프 지연을 방지합니다.
2. **3D 안면 인식 (`Face3DDetector`, `tools/detect_face.py`)**:
   - SDK의 `FaceDetector`로 바운딩 박스, 양쪽 눈(`right_eye`, `left_eye`), 코(`nose`) 좌표를 얻습니다.
   - 양 눈 간 픽셀 거리가 `10 px` 초과이면 인간 평균 동공간 거리(`NOMINAL_IPD_METERS = 0.063 m`) 기반 깊이 `70%` + 평균 얼굴 폭(`NOMINAL_FACE_WIDTH_METERS = 0.14 m`) 기반 깊이 `30%`를 가중 평균해 깊이를 추정하고 `[0.20 m, 4.00 m]`로 클램핑합니다.
   - 카메라 좌표 `(x_cam, y_cam, z_cam)`을 로봇 기준 좌표 `(x_robot=z_cam, y_robot=-x_cam, z_robot=-y_cam)`으로 바꾼 뒤 `azimuth`/`elevation`을 계산합니다.
   - `look_at_face=True`이거나 `VisionConfig.auto_gaze_enabled=True`이면 `look_at_world_pose(x, y, z)`로 목표 포즈를 만들어 `GotoQueueMove`로 시선을 맞춥니다.
   - 응답의 `recognized_person.name`은 `VisionConfig.registered_person_name`(기본 `"사용자"`)을 사용합니다.
3. **YOLOv8 객체 인식 (`YOLODetector`, `tools/detect_objects.py`)**:
   - `YOLODetector.get_instance("yolov8n.pt")`는 첫 `detect()` 호출 시 `ultralytics.YOLO`를 지연 로딩해 앱 부팅 시간을 아낍니다(`conf_threshold=0.30`).
   - 영어/한국어 `target_object` 필터링과 `COCO_KO_TRANSLATIONS`를 이용한 한국어 개수 요약을 반환합니다.
4. **`camera` vs `head_tracking`**:
   - `camera` 도구는 JPEG Base64(`b64_im`)를 반환해 **LLM의 멀티모달 비전 능력**으로 자유로운 장면 설명("내가 들고 있는 게 뭐야?")을 수행합니다.
   - `head_tracking` 도구는 데몬의 지속적 얼굴 추적(`movement_manager.set_head_tracking`)을 켜거나 끕니다.

### 2. 장기 기억 (`memory.py`, `remember.py`, `forget.py`)
- **저장 위치**: `instance_path`가 있으면 `<instance_path>/memory.v1.json`, 없으면 `$XDG_DATA_HOME/reachy_mini_conversation_app/memory.v1.json`(기본 `~/.local/share/...`).
- **무결성 보장**: `_write_memory_file`은 PID가 붙은 임시 파일에 먼저 쓴 뒤 `tmp_path.replace(path)`로 원자적 교체를 수행하며 `_STORE_LOCK`으로 동시성을 보호합니다.
- **제한 및 중복 제거**: 최대 `MAX_FACTS = 60`개, 항목당 `MAX_FACT_CHARS = 280`자. `add_memory_fact()`는 공백을 정규화하고 대소문자 무시 완전 일치 시 기존 항목을 반환하며, `forget_memory_fact()`는 부분 문자열 매칭으로 첫 번째 일치 항목을 삭제하고 나머지 후보를 `other_matches`로 알려줍니다.
- **자동 주입**: 세션이 시작/재연결될 때마다 `prompts.py`가 `format_memory_for_prompt()`를 호출해 지시문 최상단에 기억 목록을 붙입니다.

### 3. 구글 캘린더 연동 (`calendar_service.py`, `get_schedule.py`)
- **이원화된 자격 증명 지원**: `.env`의 `GOOGLE_OAUTH_CLIENT_ID`/`GOOGLE_OAUTH_CLIENT_SECRET`(권장 웹 UI 팝업 플로우) 또는 로컬 `credentials.json`/`google_credentials.json`/`client_secret.json`을 지원합니다.
- **웹 OAuth 2.0 흐름**: Settings 화면에서 `/api/calendar/auth-url` 요청 → Google 로그인 팝업 → `/api/calendar/oauth2callback`에서 `state` 검증 및 토큰 교환 → `.google_token.json` 저장 → `window.opener.postMessage({ type: "GOOGLE_OAUTH_SUCCESS" })`로 UI 자동 갱신.
- **무중단 데모 폴백**: 토큰이 없거나 만료(`401` 시 자동 로그아웃), 네트워크 오류가 발생해도 에러로 멈추지 않고 `DEFAULT_SCHEDULE_EVENTS`(한국어 샘플 일정 5건)를 반환(`is_default: True`)합니다.

---

## 핵심 포인트 / 주의사항
1. **`--no-camera` 옵션의 영향**: CLI에서 `--no-camera`를 주면 `deps.camera_enabled = False`가 되어 `camera`, `detect_face`, `detect_objects` 도구가 모두 즉시 `{"error": "Camera is disabled"}`를 반환합니다(웹 UI의 `/api/camera/stream` 프리뷰 자체는 `CameraService`를 직접 호출하므로 독립적으로 동작할 수 있습니다).
2. **가중치/모델 다운로드**: `YOLODetector`는 첫 호출 시 `yolov8n.pt` 가중치를 필요로 하며, `Face3DDetector`는 `reachy_mini` SDK의 내장 얼굴 탐지 모델에 의존합니다.
3. **기억의 반영 시점**: `remember`나 `forget`으로 `memory.v1.json`을 수정하면 파일에는 즉시 반영되지만, 시스템 프롬프트 상단의 기억 목록은 **다음 세션 연결(또는 페르소나 재적용)** 시점에 새로 주입됩니다.

---

## 학습 체크포인트
1. 시뮬레이터 환경에서 실제 웹캠이 없어도 `CameraService.get_frame_bgr()`가 `None` 대신 이미지를 반환하는 이유는 무엇인가요?
2. 장면 묘사를 위해서는 `camera` 도구를, 거리/방향 측정과 시선 정렬을 위해서는 `detect_face` 도구를, 물체 개수를 셀 때는 `detect_objects` 도구를 구분해 쓰는 이유는 무엇일까요?
3. `GoogleCalendarService.get_events()`가 토큰이 없을 때도 `is_default: True`와 함께 일정 목록을 반환하도록 설계한 이유는 무엇인가요?

[← 07. LLM 도구, 백그라운드 작업 및 MCP](07_tools_and_mcp.md) | [목차](00_README.md) | [다음: 09. 페르소나 프로필과 프롬프트 조합 →](09_personalities_and_prompts.md)
