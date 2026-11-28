[← 08. 비전, 장기 기억 및 구글 캘린더](08_vision_memory_calendar.md) | [목차](00_README.md) | [다음: 10. 웹 UI, REST API 및 JSON-RPC →](10_web_ui_and_rpc.md)

# 09. 페르소나 프로필, 프롬프트 조합 및 프로필별 도구 관리

## 이 문서에서 배우는 것
- 선언적 프로필 파일 `profile.md` (스키마 버전 1)의 TOML Front Matter와 Markdown 본문 구조를 이해한다.
- 번들 프로필, 외부 프로필, UI 생성 사용자 프로필(`user_personalities/`), 잠금 모드(`LOCKED_PROFILE`)의 해석 우선순위를 파악한다.
- 원본 `profile.md`를 건드리지 않고 `profile_toolsets.json`으로 도구 목록을 덮어쓰고 복원하는 메커니즘을 배운다.
- 한국어 데스크 동반자 페르소나(`profiles/desk_companion_ko/profile.md`)의 핵심 프롬프트 설계 전략을 분석한다.

---

## 핵심 개념 & 큰 그림

### 프로필 → 프롬프트 & 도구 조합 흐름

```mermaid
flowchart TD
    Select["활성 프로필 선택\n(LOCKED_PROFILE > --profile > startup_settings > .env > default)"] --> ReadMD["profile_store.py: read_profile()\n+++ TOML 메타데이터 +++ + Markdown 본문"]

    ReadMD --> Voice["prompts.py: get_session_voice()\nprofile.voice -> backend 기본 보이스"]
    ReadMD --> Greet["prompts.py: get_session_greeting_prompt()\nprofile.greeting -> DEFAULT_GREETING_PROMPT"]
    ReadMD --> Inst["profile.instructions"]
    Mem["memory.py: format_memory_for_prompt()"] --> Combine["prompts.py: get_session_instructions()\n기억 + 지시문 결합"]
    Inst --> Combine

    ReadMD --> DefTools["profile.default_tools"]
    Override["profile_toolsets.py\n(profile_toolsets.json 오버라이드 확인)"] --> Effective["유효 도구 목록"]
    DefTools --> Effective
    Effective --> CoreTools["core_tools.initialize_tools()\n(+ SystemTool 항상 추가)"]
```

---

## 관련 파일 및 주요 심볼 맵

| 파일 | 핵심 심볼 | 역할 |
| :--- | :--- | :--- |
| `profile_store.py` | `ProfileDefinition`, `read_profile()`, `write_profile()`, `canonical_profile_name()` | `profile.md` 스키마 v1 파싱/검증 및 원자적 저장 |
| `profile_toolsets.py` | `read_profile_tool_names()`, `write_profile_tool_override()`, `clear_profile_tool_override()` | `profile_toolsets.json` 기반 프로필별 도구 오버라이드 관리 |
| `personality.py` | `list_personalities()`, `available_tool_catalog()`, `save_user_personality()`, `delete_personality()` | 번들/사용자 프로필 CRUD 및 선택 가능 도구 카탈로그 생성 |
| `prompts.py` | `get_session_instructions()`, `get_session_voice()`, `get_session_greeting_prompt()` | 장기 기억 + 프로필 지시문 + 보이스/인사말 조합 |
| `avatars.py` | `avatar_id_for()`, `read_avatar_svg()`, `AVATAR_BY_PROFILE` | 프로필별 SVG 아바타 해석 (`avatar.svg` → 내장 맵 → `default.svg`) |
| `profiles/desk_companion_ko/profile.md` | (한국어 데스크 동반자 정의) | 한국어 존댓말 응답, 도구 호출 트리거, 수면 규칙 정의 |

---

## 동작 흐름 상세 해설

### 1. 선언적 프로필 포맷 `profile.md` (`profile_store.py`)
모든 프로필 디렉터리는 코드 없이 데이터만 포함하는 `profile.md` 1개 파일로 정의됩니다.
- **필수 구조**: `+++`로 감싼 TOML Front Matter + 비어 있지 않은 Markdown 본문.
- **허용 메타데이터 필드 (`_PROFILE_METADATA_FIELDS`)**:
  - `schema_version` (필수, 정수 `1`만 허용)
  - `default_tools` (필수, 문자열 리스트 — 빈 리스트 `[]`도 유효하며 다른 프로필에서 상속하지 않음)
  - `voice` (선택, 문자열)
  - `greeting` (선택, 문자열 — 세션 시작 시 모델이 말할 첫 인사 유도 프롬프트)
  - `hidden` (선택, 불리언 — `true`면 UI 목록에서 숨김)
- 알 수 없는 필드가 들어가면 `ProfileFormatError`가 발생해 오타를 즉시 잡습니다.

### 2. 프로필 저장소 계층 및 잠금 모드 (`config.py`, `personality.py`)
1. **번들/외부 프로필 (`config.PROFILES_DIRECTORY`)**: 기본값은 `profiles/`(또는 패키징된 `reachy_talk_data/profiles/`). `REACHY_MINI_EXTERNAL_PROFILES_DIRECTORY`로 교체 가능(단, 내장 프로필과 이름이 겹치면 시작 시 충돌 오류 발생).
2. **사용자 생성 프로필 (`user_personalities/<name>/profile.md`)**: UI의 "Custom" 기능으로 생성되며, 대시보드 실행 시 `instance_path/user_personalities/`, 콘솔 실행 시 `external_content/user_personalities/`에 저장됩니다. 번들 프로필은 UI에서 삭제할 수 없으며, 현재 활성 또는 시작 프로필로 지정된 사용자 프로필도 삭제가 차단됩니다.
3. **잠금 모드 (`LOCKED_PROFILE`)**: `config.py`의 `LOCKED_PROFILE` 상수를 특정 프로필명으로 설정하면 시작 시 존재 여부를 검사하고, 모든 UI 프로필 전환/편집/도구 편집/Space 관리를 비활성화합니다.

### 3. `profile_toolsets.json` 오버라이드 (`profile_toolsets.py`)
- **왜 별도 파일에 저장하는가?**: 번들 프로필(`profiles/`)은 읽기 전용 취급이므로, 사용자가 웹 UI(`Tools → Tool access`)에서 도구를 켜고 끌 때 `profile.md`를 직접 고치지 않고 인스턴스 경로의 `profile_toolsets.json`에 오버라이드를 기록합니다.
- **조회 순서**: `read_profile_tool_names(profile, instance_path)`는 먼저 `profile_toolsets.json`에 해당 프로필 키가 있는지 확인(빈 리스트 `[]` 오버라이드도 유효!)하고, 없을 때만 `profile.md`의 `default_tools`를 사용합니다.
- **복원 및 Space 제거 연동**: "Reset to defaults"는 해당 키를 삭제(`clear_profile_tool_override`)합니다. 반면 `tool-spaces remove` 실행 시에는 `disable_profile_tools_by_prefix()`가 해당 Space의 도구만 제거한 명시적 오버라이드를 기록해 기본 프로필에서도 제거 상태가 유지되게 합니다.

### 4. `profiles/desk_companion_ko/profile.md` 설계 분석
한국어 스마트 데스크 동반자 페르소나는 실제 음성 대화 테스트에서 드러난 LLM 실수를 방지하기 위해 구체적인 규칙을 담고 있습니다.
- **음성 최적화 말투**: 부드러운 존댓말(해요체), `1~2문장` 제한, 숫자·시각의 한국어 낭독 형태 지시, 도구 호출 전 `"확인해 볼게요"` 같은 불필요한 지연 멘트 금지.
- **환각 방어**: Whisper가 무음에서 생성하는 방송 클로징 환각 멘트(`"MBC 뉴스..."`, `"구독과 좋아요"`, `"먹방끝"`)에 반응하지 않도록 프롬프트 수준에서도 이중 차단.
- **도구별 명확한 트리거**:
  - `detect_face`: `"나 쳐다봐"`, `"나 누구야?"` 등 → 결과의 `recognized_person.name`을 반드시 호칭으로 사용.
  - `detect_objects`: `"책상 위에 뭐 있어?"` 등 사물/인식 요청.
  - `get_schedule`, `pollen_robotics_reachy_mini_time_tool__get_time`, `pollen_robotics_reachy_mini_weather_tool__get_weather`.
  - `pomodoro_timer` + `task_status`/`task_cancel`: 남은 시간·취소 요청 시 `task_status`를 **`tool_id` 없이** 먼저 호출해 정확한 ID를 얻은 뒤 `task_cancel`을 호출하도록 명시(도구 이름 `"pomodoro_timer"`를 ID로 넘기는 실수 방지).
- **엄격한 종료(`go_to_sleep`) 규칙**: `"감사합니다"`, `"수고했어"` 같은 일상 인사에는 절대 `go_to_sleep`을 부르지 않고, 명시적 종료 지시(`"종료해"`, `"잘 자"`, `"이제 쉬어"`)에만 도구를 호출하고 말로만 종료한다고 하지 못하게 못 박아 두었습니다.

---

## 핵심 포인트 / 주의사항
1. **실시간 반영 방식**: `apply_personality()`는 프로필이 바뀌면 새 지시문·보이스·도구 세트를 로드한 뒤 세션을 재시작(`_restart_session` / `request_backend_restart`)합니다. `profile.md`를 디스크에서 직접 수정한 경우에도 프로필을 다시 선택하거나 앱을 재시작해야 반영됩니다.
2. **아바타 동기화 (`avatars.py`)**: 백엔드 `avatars.py`의 `AVATAR_BY_PROFILE`과 프런트엔드 `static/js/constants.js`의 `AVATAR_BY_PROFILE`은 수동으로 맞춰집니다. 새 프로필에 전용 아이콘을 주려면 프로필 디렉터리에 `avatar.svg`를 두면 가장 먼저 우선 적용됩니다.

---

## 학습 체크포인트
1. 번들 프로필(`profiles/default/profile.md`)을 직접 수정하지 않고도 사용자가 웹 UI에서 도구 구성을 커스터마이즈할 수 있는 이유는 무엇인가요?
2. `desk_companion_ko/profile.md`에서 뽀모도로 타이머를 취소할 때 반드시 `task_status`를 `tool_id` 없이 먼저 부르도록 지시한 이유는 무엇인가요?
3. `prompts.py`의 `get_session_instructions()`에서 `profile.instructions`가 비어 있거나 잘못된 경우 어떤 안전 폴백이 동작하나요?

[← 08. 비전, 장기 기억 및 구글 캘린더](08_vision_memory_calendar.md) | [목차](00_README.md) | [다음: 10. 웹 UI, REST API 및 JSON-RPC →](10_web_ui_and_rpc.md)
