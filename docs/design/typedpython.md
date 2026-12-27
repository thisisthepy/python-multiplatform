# TypedPython, 설계 제안

> **참고 (2026-10-03):** §4.4 가 전제하는 스텁 매니페스트(`pythonx-map.toml`, 그리고 그것을 읽어
> `pythonx.*` 스텁을 내던 `StubManifest`/`renderPythonicStubs`)는 이 저장소의 스텁 생성기에서
> 제거되었고(`238119b7`), **pythonx-compose 저장소로 옮겨 갔다.** 이 저장소의 `PythonStubsTask` 는
> 이제 Kotlin 모듈 경로·Kotlin 이름의 스텁만 낸다(SPEC B-7,
> [`pyi-generation-design.md`](pyi-generation-design.md)). 아래 제안 본문은 수정하지 않았다.

> **이 문서는 설계 제안이지 사양이 아니다.** 사양은 `docs/SPEC.md`, 의도는 `docs/INTENT.md` 에 있고,
> 이 문서의 내용을 그 둘에 반영할지는 사용자가 정한다. 아래의 이름·표기·단계 구분은 전부 논의용이며
> 구현하면서 달라질 수 있다.

> **결정 (2026-10-02, 사용자):** TypedPython 은 별도 레포가 아니라 **PythonMultiplatform 의 기본
> 동작**이다. 범위는 **"검사는 기본, 컴파일은 opt-in"**, 사용자 프로젝트의 파이썬 코드는 빌드할 때
> 항상 정적 타입 검사를 거치고, 네이티브 컴파일은 표시한 코드에만 적용된다 (§2.3).

---

## 1. 동기

Rust 와 TypeScript 가 AI 에이전트와 잘 맞는 이유는 언어 자체보다 **컴파일러가 돌려주는 피드백 루프**에
있다.

- 에러가 위치와 원인을 짚는다.
- 타입이 곧 문서다. 에이전트가 읽을 계약이 코드 안에 있다.
- "컴파일된다" 가 정합성의 기준선이 된다.

파이썬에는 이 루프가 없다. 그래서 AI 가 코드를 쓰는 비중이 커질수록 파이썬은 불리해진다.
TypedPython 의 목표는 **새 언어를 만들지 않고, 파이썬 문법 그대로 이 루프를 갖추는 것**이다.
여기에 두 가지를 더한다.

1. 타입이 확정된 코드는 **네이티브로 컴파일**해서 앱에 싣는다. PythonMultiplatform 의 배포 목표인
   "파이썬 부분도 컴파일된 채로 들어간다" 와 같은 자리다.
2. GPU 커널과 CPU SIMD 를 **별도 언어(CUDA, Metal Shading Language, Mojo) 없이** 파이썬 서브셋으로
   쓴다. 2026-10-04 에 탐색에서 약속으로 올라갔다 (INTENT §1.5, §5).

## 2. 원칙

### 2.1 유효한 파이썬만

새 문법·키워드를 만들지 않는다. TypedPython 코드는 **수정 없이 CPython 에서 그대로 실행돼야 하고**,
그 상태가 디버깅 모드다.

모조는 `fn` 같은 새 문법을 넣으면서 "파이썬 슈퍼셋" 약속에서 물러섰다. 기존 도구(IDE, 린터, 테스트
러너, CPython 자체)와의 호환을 잃는 순간 "파이썬을 남게 한다" 는 목표와 어긋나므로 그 길을 피한다.

### 2.2 코틀린식 계약

**시그니처는 명시하고, 지역은 추론한다.**

- Rust/TS 의 관례와 같다. 공개 경계에 타입이 적혀 있어야 에이전트와 사람이 계약을 읽는다.
- Pyrefly 가 파라미터를 추론하지 않는 것과도 맞는다 (§4.1).
- 코틀린의 추론이 되는 이유는 추론기가 강해서가 아니라 **언어가 재할당을 금지하기 때문**이다.
  TypedPython 은 같은 효과를 **금지 목록**으로 얻는다 (§3).

### 2.3 검사는 기본, 컴파일은 opt-in

축이 둘이다. **검사**는 PythonMultiplatform 빌드의 기본 동작이고, **컴파일**은 표시한 코드에만
적용된다.

| 등급 | 대상 / 표기 (안) | 보장 | 출력 |
|---|---|---|---|
| 0 | 서드파티 패키지 (의존성) | 없음, 검사하지 않는다 | 바이트코드 (pypackpack 이 받은 그대로) |
| 1 `checked` | **사용자 프로젝트의 파이썬 코드 전부, 기본값** | 빌드 타임 타입 오류, `Any` 유출 0 (§4.2) | 바이트코드 |
| 1 `compiled` | `@compiled` (내장 이름, import 없음) | `checked` + §3.1 금지 목록 | C 확장 모듈 (NEON · AVX 벡터화, §5.3) |
| 2 `kernel` | `@kernel` | 객체·힙 할당 없음, 고정 dtype | SPIR-V / MSL (직접) / WGSL / PTX, 빌드 타임 (§5) |

- **사용자 코드는 표시하지 않아도 검사된다.** 타입 오류가 있으면 Kotlin 컴파일 에러처럼 빌드가
  실패한다. TS 의 `strict` 기본값과 같은 위치다.
- **서드파티는 검사하지 않는다.** 그 대신 사용자 코드가 서드파티를 부르는 지점에서, 그 패키지의
  스텁(`.pyi`, `py.typed`)이 있으면 그것을 믿고 없으면 그 경계를 `Any` 출처로 표시한다. `Any` 가
  사용자 코드 안으로 퍼지면 그 지점에서 에러가 난다 (§4.2).
- **컴파일은 선택이다.** `checked` 코드는 타입이 이미 확정돼 있으므로 `@compiled` 를 붙이는 비용은
  §3.1 금지 목록을 지키는 것뿐이다.
- 등급 사이의 경계에서는 **검사된 변환**이 일어난다.

## 3. 등급 1, checked / compiled

### 3.1 금지 목록

`compiled` 코드에서는 다음을 컴파일 에러로 다룬다. `checked` 코드에서는 경고로 보고한다, 기본 검사가
기존 파이썬 관용구를 막아 채택을 해치지 않게 하면서, `@compiled` 로 옮기기 전에 무엇을 고쳐야 하는지
미리 보이게 하려는 것이다. (이 경고/에러 구분은 제안이다, §8.)

- 변수의 타입 재할당 (`x = 1` 뒤 `x = "a"`)
- `eval` / `exec`, 이름을 문자열로 만드는 `getattr`/`setattr`
- 런타임 클래스 변경, 몽키패칭 (`compiled` 클래스는 암묵적으로 `@final` + 고정 슬롯)
- 원소 타입이 섞인 컨테이너 (`list[int | str]` 는 명시하면 허용, 추론으로 섞이는 것은 거부)

이것이 코틀린의 `val`/`var` 보장을 파이썬 문법 안에서 재현하는 방법이다.

### 3.2 수치 타입

- 일반 `int` 는 **임의 정밀도 의미를 유지**한다. 조용히 64비트로 바꾸지 않는다.
- 고정폭이 필요하면 `i32`, `i64`, `f32` 같은 타입을 쓴다. `Annotated` / `NewType` 기반으로 정의해
  **유효한 파이썬이면서 CPython 에서도 동작**하게 한다.
- 고정폭 정수의 오버플로 의미(래핑 / 디버그 빌드에서 검사)는 미결 (§8).

## 4. 등급 1 의 구현

### 4.1 프론트엔드, Pyrefly

Meta 의 Pyrefly 를 타입 추론기로 쓴다.

- Rust 구현이라 빠르고, 대규모 코드베이스(Instagram, PyTorch, JAX)에서 쓰이고 있다.
- 지역 변수와 반환 타입을 추론하고, `pyrefly infer` 로 애노테이션을 생성할 수 있다.
- 빈 컨테이너 타입을 첫 사용처로 정하는 등 실용적인 규칙을 갖고 있다.

**포크하지 않는다.** 처음에는 CLI 와 기계 판독 가능한 출력 수준에서 붙이고, 라이브러리 임베드는
API 안정성을 확인한 뒤로 미룬다.

### 4.2 건전성 게이트, TypedPython 고유의 일

타입 체커와 컴파일러는 목표가 반대다.

- 타입 체커: 확신이 없으면 `Any` 로 물러서는 것이 미덕이다. 거짓 경고를 안 내야 하니까.
- 컴파일러: `Any` 를 만나면 최적화를 못 한다. 그것은 결함이다.

그래서 Pyrefly 를 "통과" 한 코드가 "컴파일 가능한" 코드와 같지 않다. 이 간극을 메우는 층을 둔다.

    사용자 코드(`checked` · `compiled`)에서
      Any · 미해결 타입 · object 가 섞인 유니온   → 경고가 아니라 에러
      시그니처에 애노테이션 없음                   → 에러
      §3.1 금지 목록 위반                          → `compiled` 는 에러, `checked` 는 경고

**이 게이트만으로도 독립적인 가치가 있다.** 컴파일러가 없어도 "사용자 코드에는 `Any` 가 없다" 는
보장이 생기고, 그것이 AI 친화적 피드백 루프의 핵심이다. 이후 모든 단계가 이 게이트를 전제로 한다.

### 4.3 백엔드, 자체 typed IR → C (결정 2026-10-03, #41)

**Cython 은 쓰지 않는다** (사용자: "Cython 의존 별로야. 2단계로 바로 진행하도록 해"). Cython 경로
(PR #39)는 닫았고, 거기서 검증된 의미 보존 규칙만 IR 계약으로 옮겼다.

    소스 ─ Pyrefly 추론 ─▶ frontend ─▶ typed IR ─▶ verify ─▶ cgen ─▶ C ─▶ 플랫폼 C 컴파일러 ─▶ 확장 모듈
                                        (ir.py)     (증명)     (CPython C API + tp_runtime.h)

- **IR 이 계약이다** (`typedpython/ir.py`). 각 노드는 CPython 동작으로 정의된다: 검사되는 i64 산술과
  오버플로 시 deopt(인터프리터 재실행), 파이썬식 floor 나눗셈·나머지, 정확한 int/float 비교, 리스트식
  인덱싱, `math` 모듈의 예외. C 런타임 API 는 `typedpython/runtime/API.md` 에 고정했다.
- **왜 C 인가, LLVM 이 아니라.** 모든 타깃에 C 컴파일러가 이미 있다(clang, NDK, Xcode), 새 의존이 없다.
  CPython C API 가 C 이고, 플랫폼 디버거가 그대로 쓰인다. 타입이 확정된 스칼라·배열 코드에서 중요한
  최적화(인라이닝, 벡터화)는 C 컴파일러가 이미 한다. IR 이 안정 계층이라 LLVM 백엔드는 나중에도 붙일 수 있다.
- **왜 Rust 가 아닌가.** 파이썬의 별칭과 공유 변경은 Rust 소유권에 맞지 않아 생성 코드가
  `Rc<RefCell>`/`unsafe` 로 채워지고, 앱 빌드마다 Rust 툴체인 비용이 붙는다(사용자 확정).
- **모듈 모양.** 확장 모듈은 원래 소스를 자기 네임스페이스에서 먼저 실행하고, 컴파일된 함수만 C 함수로
  바꾼다. 원래 함수는 `__typedpython_interpreted__` 에 남아 deopt 때 같은 전역·같은 클래스로 실행된다.
- **순서.** 스칼라 int/float/bool 과 컴파일된 함수끼리의 호출 → `list[float]`/`list[int]` 의 네이티브
  배열 → 고정 레이아웃 클래스.

### 4.3.1 안전성은 IR 에서 증명한다 (SPEC N-9)

사용자 결정: "IR 단계에서 안전성을 증명하도록 해". C 를 만들기 전에 `verify.py` 가 IR 에서 증명한다,
정의 전 사용 없음, 노드 타입 일치, 비순수 함수에 deopt 노드 없음, 배열 접근은 경계 증명 또는 런타임 검사
유지, 배열 파라미터는 인덱싱·저장·len 만, OBJ 참조는 하나의 소유 규칙. **증명하지 못한 함수는 컴파일하지
않고** 인터프리터에 남기며 이유를 진단으로 낸다. 생성 C 는 `tp_runtime.h` 헬퍼로만 메모리와 `PyObject`
를 다룬다. 증명 밖의 안전망: ASan/UBSan, 인터프리터와의 차등 테스트, IR 수준 퍼징.

차등 테스트의 위치 (#41 M2 기준, 경로는 `python-multiplatform-ksp/src/test/python/`):

| 경우 | 테스트 |
|---|---|
| i64 오버플로 경계 | `test_runtime.py::test_checked_arithmetic_matches_bigint_and_deopts_exactly_on_overflow`, `test_neg_i64_deopts_only_for_int64_min`, `test_fuzz_checked_arithmetic_against_bigint`; 컴파일된 함수에서 `test_cgen.py::test_i64_overflow_in_a_pure_function_deopts_to_the_big_int_result`, `test_native_int_impure.py::test_binary_ops_at_the_i64_boundary_equal_cpython`, `test_min_floordiv_minus_one_promotes` |
| 음수 floor 나눗셈과 나머지 | `test_runtime.py::test_floordiv_i64_is_python_floor_division`, `test_mod_i64_has_the_sign_of_the_divisor`, `test_fuzz_floordiv_mod_i64`, `test_floor_mod_sign_and_zero_cases_spelled_out`, `test_fuzz_float_floordiv_mod` |
| 0 으로 나누기 | `test_runtime.py::test_int_division_by_zero_messages_are_cpythons`, `test_float_division_by_signed_zero_raises_cpythons_message`; `test_cgen.py::test_integer_division_by_zero_has_cpythons_message`, `test_native_int_impure.py::test_division_by_zero_after_a_side_effect` |
| NaN 과 inf | `test_runtime.py::test_float_division_family_is_bit_exact_with_cpython`, `test_int_float_comparison_named_hard_cases`, `test_math_named_error_cases`, `test_math_one_argument_fuzz_is_bit_exact` (NaN 은 "어떤 NaN", 그 밖은 IEEE 비트 비교); `test_pipeline.py::test_fastmath_keeps_nan_checks` |
| 벤치마크 출력 | `test_benchmark_outputs.py`: 다섯 벤치마크를 `run.py verify` 크기로 컴파일 실행해 인터프리터 출력과 비교, TypedPython CI 가 develop 의 매 push 마다 돌린다 |

### 4.3.2 증분 컴파일 (SPEC N-10)

사용자 결정: "증분 컴파일도 지원하도록 해. 빌드 속도 너무 오래 안걸리게". 단위는 모듈. 키는 소스 해시 +
의존 모듈의 **인터페이스** 해시(타입 시그니처) + 컴파일러 버전 + 플랫폼 + 빌드 플래그. 본문만 바뀌면
인터페이스 해시가 그대로라 의존 모듈은 다시 컴파일하지 않는다. C 오브젝트는 모듈별로 캐시한다.
Gradle 태스크는 입력·출력을 정확히 선언해 up-to-date 판정과 빌드 캐시가 함께 작동한다.

pypackpack 의 native compile slot 이 C 를 확장으로 빌드하므로 캐시는 두 층으로 나뉜다(#113).
`pipeline.generate_project` 는 소스 → C 만 캐시한다: 모듈마다 `.c` 하나, 그리고 `tp_runtime.h` 가 있는
디렉터리. 키는 소스 + 의존 모듈 인터페이스 해시 + 컴파일러 버전이고, C 는 플랫폼·컴파일러·플래그를 읽지
않으므로 그것들은 키에 넣지 않는다. 바뀌지 않은 모듈은 바이트가 같은 `.c` 로 재사용되어 slot 의 C → 확장
캐시도 맞는다. 테스트가 쓰는 `compile_project`(프로세스 안에서 빌드)는 그대로 둔다.

### 4.3.2a `emit-c` manifest (SPEC N-10, #25 1단계)

Gradle 쪽(#25 2단계, python-multiplatform-gradle-plugin)은 TypedPython 을 이 CLI 로 돌리고 manifest 를
pypackpack `BundleRequest` 로 옮긴다. pypackpack 은 TypedPython 을 실행하지 않는다.

    python -m typedpython emit-c PATHS... --root DIR --cache DIR --manifest FILE

- `PATHS`: 파일 또는 디렉터리(재귀, `typedpython check` 와 같은 규칙). `--root`: 모듈 이름의 기준
  디렉터리(ppp 패키지의 `python/` 루트에 해당). `--cache`: `generate_project` 의 소스 → C 캐시.
  `--manifest`: 쓸 파일. 상위 디렉터리는 만든다.
- 종료 코드: 0 manifest 를 씀, 1 게이트 오류(manifest 를 쓰지 않음, 원인은 stderr), 2 게이트를 실행할 수 없음.
  C 컴파일러는 실행하지 않는다.

형식(버전 1). 키 이름은 pypackpack `docs/design/compile-slot.md` 의 Kotlin 필드 이름과 같다.

```json
{
  "format": "typedpython-emit-c",
  "version": 1,
  "compilerVersion": "<pipeline.COMPILER_VERSION>",
  "projectRoot": "/abs/proj",
  "runtimeInclude": "/abs/.../typedpython/runtime",
  "nativeModules": [
    {"moduleName": "app.physics.nbody", "file": "app/physics/nbody.py",
     "sources": ["/abs/cache/.../nbody.c"], "includeDirs": ["/abs/.../typedpython/runtime"],
     "defines": {}, "status": "rebuilt",
     "skippedItems": [{"name": "main", "file": "app/physics/nbody.py", "line": 30, "message": "..."}]}
  ],
  "notNativeModules": [
    {"module": "app.util", "file": "app/util.py", "kind": "NOT_MARKED", "items": []},
    {"module": "app.text", "file": "app/text.py", "kind": "NOTHING_COMPILED",
     "items": [{"name": "f", "file": "app/text.py", "line": 2, "message": "..."}]}
  ]
}
```

- `nativeModules[i]` → `ExtensionModuleSource(moduleName, sources, includeDirs, defines)`. `file`, `status`,
  `skippedItems` 는 보고용이다(일부 함수가 인터프리트로 남는 것은 경고가 아니다, compile-slot.md §4).
- `notNativeModules[i]` → `NotNativeModule(module, kind, items)`, `items[j]` → `SkippedItem(name, file, line, message)`.
  `line` 은 없으면 `null`.
- 모든 경로는 절대 경로(`/` 구분). `file` 만 `projectRoot` 기준 상대 경로다.
- 패키지 `__init__.py` 는 어느 목록에도 넣지 않는다(compile-slot.md: TypedPython 은 `__init__` 을 넘기지 않는다).
  그 밖의 모듈은 정확히 한 목록에 들어간다. 순서는 입력 파일 순서(디렉터리는 정렬)다.
- `sources` 는 캐시 안의 `.c` 를 가리킨다. 바뀌지 않은 모듈은 같은 경로, 같은 바이트다.
- 버전을 올리는 변경: 키 제거나 의미 변경. 키 추가는 버전을 올리지 않는다.

### 4.3.3 고정 레이아웃 클래스 (SPEC N-11, M2b)

**레이아웃이 CPython 에서도 고정일 때만** 고정 접근으로 컴파일한다, 사용자가 `__slots__` 를 직접 쓴 클래스.
컴파일러가 `__slots__` 를 몰래 더하면 `__dict__`·`vars()`·속성 추가가 CPython 과 달라지므로("같은 결과" 원칙
위반) 하지 않는다. binary-trees 벤치의 `Node` 는 그래서 `__slots__ = ("left", "right")` 를 소스에 적어야
컴파일되고, 그 변경은 모든 언어 열에 공평하게 적용되도록 벤치 소스 자체에 넣는다(CPython 기준선 재측정 필요).

- **필드 접근:** `type(x) is C` 로 가드된 값의 필드는 member descriptor 의 오프셋으로 바로 읽고 쓴다. 오프셋은
  모듈 초기화 때 클래스 사전의 descriptor 가 정말 member descriptor 인지 확인하고 잡는다. 값은 객체 그대로다.
- **순수성:** 슬롯 읽기는 사용자 코드를 실행하지 않으므로 효과가 아니다, `check(node)` 같은 재귀 순회가
  순수 함수로 남아 i64 경로를 쓸 수 있다.
- **생성:** `__init__` 이 매개변수를 각 슬롯에 한 번씩 대입하기만 하면 `C(a, b)` 를 할당 + 슬롯 채우기로
  내린다. 그 밖의 `__init__` 은 객체 호출로 남는다.
- **메서드(예정):** `self` 를 `type(self) is C` 로 가드한 함수로 컴파일한다. 아직 구현 전이다.
- **IR (구현됨, #124):** `FieldGet`, `FieldSet`, `New`, `IsExact`, `CheckExact`, `Is`, `ClassDecl`, `Param.cls`.
  검증기는 정확한 타입 증명이 없는 필드 접근, 슬롯 밖 필드, 생성자 규칙 위반을 거부한다.
- **초기화 뒤 변경 (구현됨):** 슬롯 접근마다 정확한 타입과 클래스의 `tp_version_tag` 를, 생성마다 전역 바인딩을
  확인하고, 다르면 일반 경로(비순수) 또는 deopt(순수)로 간다. 세부는 SPEC N-11.

검토하고 기각한 경로:

- **Cython**: 사용자 결정으로 폐기(위).
- **mypyc**: 타입 체커가 mypy 에 묶여 있어 Pyrefly 와 판정이 갈라진다.
- **Nuitka**: 동작 동일성을 우선해 타입 특수화를 하지 않는다.
- **LPython**: 업스트림 활동이 LFortran 쪽으로 옮겨간 것으로 보인다.
- **Rust 생성**: 위.

### 4.3.3a 재귀 (SPEC N-8, #57)

호출 사이클(직접·상호 재귀)은 컴파일한다. 컴파일된 프레임에는 파이썬 프레임이 없으므로 모든 컴파일
함수의 진입에서 `tp_enter_call()`, 모든 출구(ok·error·deopt)에서 `tp_leave_call()` 을 부른다. 진입은
스레드별 컴파일 프레임 수에 현재 파이썬 프레임 깊이(`PyThreadState_GetFrame`/`PyFrame_GetBack`, 공개 API 만,
최상위 프레임 동일성으로 캐시)를 더해 `Py_GetRecursionLimit()` 와 비교하고, 넘으면 CPython 과 같은
`RecursionError("maximum recursion depth exceeded")` 를 낸다. 이어서 `Py_EnterRecursiveCall` 이 C 스택을
지킨다. **측정(3.13.0, 3.14.7, 기본 한도 1000):** 인터프리터와 컴파일 재귀 모두 같은 깊이(997)에서
실패하고, 인터프리터 프레임 k 개 위에서 컴파일 재귀를 시작해도 `최대 n + (추가 프레임 수)` 가 일정해
오프셋이 없다. 오프셋이 생기는 곳은 둘이다. (1) 한도를 C 스택이 먼저 닫을 만큼 올리면(예: 100만) C 가드의
메시지가 나온다, 3.13 은 `maximum recursion depth exceeded in compiled code`, 3.14 는
`Stack overflow (used 8144 kB) in compiled code`, 인터프리터는 같은 한도에서 파이썬 한도 메시지를 낸다.
(2) 카운터는 모듈별(헤더가 `static`)이라, 한 컴파일 모듈의 두 프레임 사이에 **다른** 컴파일 모듈의
프레임이 끼면 그 프레임은 세지 않는다. 테스트는 두 경우 모두 "둘 다 예외를 내고 죽지 않는다" 만 단언하고
깊이를 기록한다(`test_recursion.py`).

### 4.3.3b 파이썬 깊이는 구간마다 한 번 잰다 (#125, 에이전트 제안, 확인되지 않음)

4.3.3a 의 진입 검사는 컴파일 프레임마다 세 가지를 부른다: `PyThreadState_GetFrame` (`tp_python_depth`,
최상위 프레임 동일성 캐시를 위해), `Py_GetRecursionLimit`, `Py_EnterRecursiveCall`. 출처는 CPython
v3.15.0rc1 태그다.

- **파이썬 깊이: 옮긴다.** wrapper 의 impl 호출 하나를 *구간* 으로 본다. 구간 안에서 컴파일 프레임 밑의
  파이썬 프레임은 바뀌지 않는다. 사이에 도는 파이썬 코드(콜백, `__del__`, 시그널 처리기, redo)는 쌓은
  프레임을 모두 걷고 C 로 돌아오고, 그 밑의 프레임은 위에서 C 가 도는 동안 끝날 수 없다.
  `PyThreadState_GetFrame` (`Python/pystate.c:2120`) 이 보는 `_PyThreadState_GetFrame`
  (`Include/internal/pycore_interpframe.h:280`, 미완성 프레임을 건너뜀)과 `PyFrame_GetBack`
  (`Objects/frameobject.c:2398`) 의 결과도 그래서 같다. 구간의 첫 검사가 재고(`tp_seg_depth`), 이후 검사는
  그 값을 쓴다. wrapper 는 impl 호출 바로 앞과 바로 뒤에서 값을 지운다(`tp_depth_seg_begin` / `_end`).
  앞의 리셋이 없으면 안쪽 wrapper 가 바깥 구간의 얕은 깊이를 쓰고, 뒤의 리셋이 없으면 바깥 구간이 안쪽의
  깊은 깊이를 계속 쓴다. 뒤의 리셋 덕에 바깥 구간은 안쪽 wrapper 가 돌아온 뒤 다음 검사에서 다시 재는데,
  이것은 예전에 `tp_python_depth` 가 다른 최상위 프레임을 보고 캐시를 바꾸던 바로 그 지점이다. 그래서
  캐시가 붙잡는 프레임 객체와 그 수명(아래)도 그대로다. 검사 값은 예전 값과 같은 수이므로
  RecursionError 가 나는 깊이와 프레임은 바뀌지 않는다. 스레드마다 `tp_tls` 에 있고, `count` 처럼 한
  스레드의 C 스택에서 호출이 LIFO 로 포개진다고 가정한다(greenlet 처럼 C 스택을 바꾸는 경우는 `count` 도
  이미 맞지 않는다).
- **재귀 한도: 옮기지 않는다.** `Py_GetRecursionLimit` (`Python/ceval.c:7`) 은 interp 의 값을 읽는다.
  `Py_SetRecursionLimit` (`Python/ceval.c:14`) 는 stop-the-world 로 바꾸지만, 같은 스레드에서는 컴파일 코드의
  어느 `Py_DECREF` 든 `__del__` 을, 어느 호출이든 콜백을 돌릴 수 있고 거기서 `sys.setrecursionlimit` 을
  부를 수 있다. 인터프리터는 다음 프레임에서 새 한도를 본다(`_Py_EnterRecursivePy`,
  `Python/ceval_macros.h:406`, `py_recursion_remaining` 은 `Py_SetRecursionLimit` 이 고친다). 바뀐 것을 알 공개
  수단이 없으므로 프레임마다 읽는다.
- **C 스택 가드: 옮기지 않는다.** 3.15 의 `Py_EnterRecursiveCall` (`Python/ceval.c:3576` →
  `_Py_EnterRecursiveCallTstate`, `Include/internal/pycore_ceval.h:233`) 은 계수기가 아니라 이 프레임의 스택
  주소를 `c_stack_soft_limit` 와 비교한다(`_Py_MakeRecCheck`, 같은 파일 211행). 깊은 프레임일수록 주소가
  다르므로 한 번만 부르면 한도를 올린 깊은 재귀가 C 스택을 넘는다. `Py_LeaveRecursiveCall` 은 빈 함수다
  (같은 파일 256행).

**관측되지 않는 근거와 시험.** `python-multiplatform-ksp/src/test/python/test_depth_once.py`. 구현 전 빨강:
생성 C 구조 시험 둘(wrapper 의 리셋, 헤더의 `tp_seg_depth`; 2026-11-13 cgen 을 일반 Python 으로 돌려 관측),
`-DTP_TRACE_DEPTH` 의 `__tp_trace_frame_reads__` 가 `down(100)` 에서 1 (예전 101, 추정). 구현 전에도
초록인 보존 시험: 한도 주변 모든 파이썬 깊이와 재귀 깊이에서 인터프리터와 비교, 콜백 안의 중첩 컴파일
호출(안쪽과 바깥쪽), 재귀 도중 `__del__` 과 콜백이 한도를 낮추고 올리기, 4 스레드, `sys._getframe` 이 보는
프레임, 프레임 수명. 변이 셋: 앞 리셋 없음, 뒤 리셋 없음, 한도를 첫 프레임에서만 읽기. 빌드와 실행은 CI
에서 한다(에이전트는 빌드하지 않는다).

**기존의 차이 둘(이 변경이 만든 것이 아니다).** (1) 컴파일 프레임 위에서 돌아가는 순수 파이썬 프레임은
`py_recursion_remaining` 만으로 검사되므로 컴파일 프레임을 세지 않는다. 그 위치에서 한도에 닿으면
인터프리터보다 늦게 실패한다. 3.15 에는 인터프리터의 계수기에 프레임을 더하는 공개 API 가 없다
(`py_recursion_remaining` 은 스레드 상태의 비공개 필드). 그래서 SPEC N-8 에 알려진 차이로 적었다(리더
2026-11-21, 소유자 미확인). (2) **고침 (#125, 리더 2026-11-21).** 예전에는 캐시가 안쪽 구간의 최상위
프레임(콜백 g)을 강한 참조로 쥐었고, g 가 돌아올 때 프레임 객체가 지역 변수를 넘겨받아(`take_ownership`,
`Python/frame.c:48`, `:119`) 그 지역은 바깥 구간이 다시 잴 때 죽었다. 이제 캐시는 `count == 0` 일 때 잰
프레임, 곧 가장 바깥 컴파일 호출 밑의 프레임만 저장한다. 그 프레임은 캐시보다 오래 산다(캐시는 `count` 가
다시 0 이 될 때 `tp_leave_call` / `tp_depth_done` 이 지운다). `count > 0` 에서 재는 경우(콜백 안의 중첩
컴파일 호출)는 최상위에서 그 캐시 프레임까지만 걷고 아무것도 저장하지 않는다. 걷는 길이는 가장 바깥 컴파일
호출 위의 파이썬 프레임 수다(보통 콜백 하나면 1). 같은 읽기에서 거부된 진입(`tp_enter_call` 이 한도나 C 스택
가드로 실패, 아무것도 세지 않음)도 고쳤다: 예전에는 `count == 0` 에서 캐시한 호출자 프레임이 다음 컴파일
호출까지 남아, 호출자가 돌아온 뒤에도 그 지역이 살았다. 이제 `tp_enter_failed` 가 그 자리에서 지운다(호출자는
아직 도는 중이라 이 decref 는 아무것도 해제하지 않는다). 시험: `test_depth_once.py` 의
`test_frame_lifetimes_and_getframe_match_the_interpreter` (develop 에서 빨강: `["probe", "del", "probe"]`,
거부된 행의 `del` 이 늦음), 변이 둘(중첩 측정도 캐시하기, 거부된 진입이 캐시를 남기기).

### 4.3.4 객체 비용: 가상 객체, refcount 생략, 영역 할당 (SPEC N-12, 설계)

사용자 지시 (2026-10-03): "Rust 쪽으로 더 가는 방법을 적용하되 cpython과 동일성을 보장할 방법을 찾아."

**왜 필요한가.** 숫자·배열 코드는 이미 Rust 근처다(nbody 31x, Rust 의 약 2배). 객체가 많은 코드는 그렇지
않다. binary-trees 는 1.7x 인데, 컴파일된 코드도 노드마다 CPython 할당(`tp_alloc`: 0 채우기, GC 헤더,
GC 추적), refcount 증감, 해제(`subtype_dealloc`)를 그대로 치르기 때문이다(#125, 아직 프로파일로 확정 전).
더 가려면 객체를 아예 만들지 않거나(가상 객체), 증감을 빼거나(refcount 생략), 한꺼번에 할당·해제해야
한다(영역 할당). 셋 다 `id()`, `__del__` 시점, `gc` 관측과 부딪칠 수 있다.

**실제 객체(N-11)의 생성 비용 (#125, 2026-11-05).** 프로파일(`benchmarks/typedpython/results/2026-10-25-binary-trees-alloc-profile.md`)
가운데 관측을 바꾸지 않고 줄일 수 있는 것은 다음과 같이 처리했다.
- 호출마다 스레드 상태를 한 번만 읽는다(#273).
- `tp_new_fixed` 는 새 객체의 슬롯을 `PyMember_SetOne` 대신 release store 로 직접 채운다. `SetOne` 이
  `Py_T_OBJECT_EX` 슬롯에 하는 일(객체 critical section 안에서 `Py_XNewRef(v)` 의 release store, 그 뒤 옛 값
  `Py_XDECREF`)에서 critical section 과 옛 값 해제만 뺀 것이다. 옛 값은 `tp_alloc` 이 0 으로 채웠으므로 NULL 이다.
  critical section 을 빼도 되는 근거: `tp_alloc` 부터 마지막 슬롯 저장까지 스레드 상태를 놓는 호출도, eval
  breaker 검사도 없어서 safepoint 가 없다. 그래서 stop-the-world 가 필요한 `gc.get_objects()` /
  `gc.get_referrers()` 는 채우기가 끝나기 전에 이 객체를 다른 스레드에 줄 수 없다. 오히려 기존 critical
  section 은 경합 시 스레드 상태를 놓을 수 있어서, 반쯤 채운 객체가 보이는 실행이 가능했다(그것도 인터프리터의
  `__init__` 실행과 같은 상태라 유효했다). 슬롯의 종류·쓰기 가능·오프셋 범위는 `tp_class_capture` 가 init 에서
  확인한다. 참조 수: 슬롯은 `Py_NewRef` 로 자기 참조를 갖는다(이것을 빼는 변이는 `test_cgen_classes.py` 에서
  segfault 로 잡힌다). 측정(참고용, load 24~27): binary-trees `check(make(18))` 의 CPU 시간 중앙값이 develop
  대비 1.08배 빠르다. 같은 부하에서 벽시계 시간은 한 회차 안에서도 2~22초로 흔들려 쓸 수 없었다.

하지 않은 것과 이유:
- **타입별 freelist.** 해제된 객체의 메모리를 붙잡으려면 클래스의 `tp_dealloc` 를 바꿔야 한다. 이것은
  2026-10-25 결정(#125 댓글)에서 미뤘다: 클래스가 뒤에 `__del__`, `__weakref__`, 서브클래스를 얻으면 바뀐 dealloc 이
  관측된다. free-threaded 빌드에서는 해제된 GC 객체의 메모리를 다른 스레드가 lock-free 로 읽을 수 있어서
  (`_Py_TryIncref` 계열) CPython 은 mimalloc 의 지연 해제(QSBR)에 기댄다. 확장이 따로 붙잡는 freelist 는 이 보장
  밖에 있으므로, 이 결정을 다시 열 때 그 근거도 함께 써야 한다.
- **GC 추적을 늦추기/생략.** 아직 사이클을 만들 수 없는 노드(자식이 `None`)를 추적하지 않는 방식은
  `gc.is_tracked`, `gc.get_objects()` 로 관측된다. 그리고 인터프리터가 나중에 슬롯에 자기 자신을 넣으면
  (`PyMember_SetOne` 은 추적을 다시 켜지 않는다) 사이클이 수거되지 않는다. 컬렉션 횟수를 줄이는 방식(할당 계수
  묶기, 임계값 조정)은 컬렉션 시점을 바꾼다. 둘 다 SPEC N-12 의 "GC 시점" 판단에 속하므로 오너 결정 사항이다.
- binary-trees 의 `main` 은 (#707 부터 컴파일되지만) 순수하지 않아서(`print`, `sys.argv`), 실제 객체를
  아예 없애는 N-12b 영역이 이 벤치마크에는 적용되지 않는다.

**동일성의 정의.** 컴파일된 코드의 모든 실행은 **어떤 유효한 CPython 실행과 구별할 수 없어야 한다.**
구별은 관측으로만 할 수 있으므로, 설계는 "관측 지점" 목록과 "관측 지점에 닿기 전에 실제 객체로 되돌린다"는
규칙으로 이루어진다. CPython 자체가 정하지 않는 것(스레드 전환 시점)은 CPython 이 고를 수 있는 실행 중
하나를 고른 것으로 본다. 컴파일된 코드는 GIL 을 놓지 않으므로, 컴파일 구간 안에서 다른 스레드가 끼어드는
실행은 생기지 않는다. 이는 CPython 이 그 구간에서 전환하지 않은 실행과 같다.

> **free-threaded 3.15t 에서 다시 볼 점 (#193, #159).** 위 문장은 GIL 빌드의 논증이다. 3.15t 에는 GIL 이 없어 다른
> 스레드가 컴파일 구간과 동시에 돈다. 그래서 다른 스레드에서 보일 수 있는 객체에 대한 아래의 최적화(특히 나의
> refcount 생략)는 스레드 지역으로 증명된 객체로 제한한다. 가상 객체는 정의상 실체화 전까지 다른 스레드가 볼 수
> 없으므로 영향이 없다.

#### 가. 가상 객체 (부분 탈출 분석 + 지연 실체화)

PyPy·GraalVM 과 같은 방식이다. N-11 클래스의 객체를 PyObject 대신 C 구조체(필드 값만)로 두고, 관측
지점에 닿기 직전에 실제 PyObject 로 만든다(실체화). 실체화된 뒤로는 인터프리터와 같은 객체이므로 결과가 같다.

- **대상 클래스.** N-11 조건에 더해 `__del__` 이 없고 `__slots__` 에 `__weakref__` 가 없는 클래스만. 이 둘이
  있으면 객체의 죽는 시점이 사용자 코드로 관측된다. `base = object` 이고 슬롯이 고정이므로 weakref 는
  `__weakref__` 슬롯으로만 생긴다.
- **관측 지점(실체화 트리거).** 아래에 닿는 가상 객체는 그 직전에 실체화한다.

  | 관측 | 이유 |
  |---|---|
  | 함수 밖으로 반환, 전역·컨테이너·실객체 필드에 저장 | 컴파일 구간 밖에서 보인다 |
  | 미지 코드 호출의 인자, `id()`, 기본 `hash()`·`repr()` | 객체 자체나 주소가 드러난다 |
  | **살아 있는 동안 일어나는 모든 미지 코드 호출** | 인자로 넘기지 않아도 `gc.get_objects()`·`gc.get_referrers()`·`tracemalloc` 이 존재와 메모리를 본다. 그래서 그 시점에 살아 있는 가상 객체는 **전부** 실체화한다 |
  | deopt | 순수 함수의 deopt 는 인자부터 인터프리터로 다시 실행하므로 내부 가상 객체는 버리면 된다. 비순수 함수는 효과 뒤 deopt 가 없다(N-9) |

  `is`, `type(x)`, `isinstance` 는 관측 지점이 아니다. 두 가상 객체의 `is` 는 할당 지점 동일성으로 정적으로
  정해지고, 가상 객체와 실객체는 같을 수 없다. 타입은 정적으로 안다.
- **실체화 순서.** 할당 순서대로 만든다. `gc.get_objects()` 의 순서도 관측되기 때문이다. 실체화는 도달
  가능한 가상 그래프 전체를 만들고 필드를 채운 뒤 진행한다.
- **효과.** 가상 객체는 미지 코드 호출이 없는 구간에서만 산다. 트리를 만들고 바로 소비하는 코드(binary-trees
  의 `check(make(d))`)는 그런 구간이다. `print` 를 섞는 루프는 매 반복 실체화하므로 지금과 같다.

#### 나. refcount 생략

- 같은 객체의 증가·감소 쌍을 빼는 것은 **그 사이 내내 다른 소유 참조가 그 객체를 살려 둔다**는 것과
  **그 사이에 미지 코드 호출이 없다**는 것을 IR 에서 증명할 때만 한다. 감소가 0 에 닿을 수 있는 지점은
  해제 지점이므로 빼지 않는다.
- 첫 대상은 빌린 읽기다. 예를 들어 `check(node.left)` 는 지금 `FieldGet` 이 새 참조를 만들어 넘기고 돌아와
  놓는다. 바깥 객체가 소유되어 있고, 그 슬롯이 그동안 쓰이지 않고, 사용자 코드가 돌지 않으면 빌린 참조로
  넘길 수 있다.
- `sys.getrefcount` 는 호출로만 관측되고, 호출은 위 조건으로 막혀 있으므로 관측되는 refcount 는 늘 정확하다.
  **free-threaded 3.15t 에서는 이 논증이 성립하지 않는다(#193, 결정 D5).** GIL 이 없으므로 다른 스레드가 그
  사이에 슬롯을 쓰고 자식을 해제할 수 있다. 그래서 빌린 읽기와 refcount 생략은 **스레드 지역으로 증명된 객체에만**
  적용하고, 나머지는 실제 참조를 잡거나 CPython 의 객체별 critical section 안에서 읽는다 (§4.3.5).

#### 다. 영역(arena) 할당

- 개수 상한이 있는 가상 객체는 C 스택에 둔다. 재귀 구조처럼 개수에 상한이 없는 가상 객체(`make(d)` 의 트리)는
  **활성(activation) 하나에 묶인 영역**에 할당하고, 그 활성이 끝날 때 한꺼번에 놓는다.
- **실객체는 영역에 두지 않는다.** CPython 이 실객체를 하나씩 해제하기 때문이다(`tp_free`). 영역에는 가상
  객체만 있고, 실체화는 영역 밖에 실객체를 새로 만든다.
- **수명.** 영역은 수명을 감싸는 가장 안쪽 범위(루프 한 반복 등)에 둔다. CPython 이 일찍 놓는 객체를 영역이
  함수 끝까지 붙잡으면 최대 메모리가 커진다. 그 차이는 `tracemalloc` 같은 관측에서 드러날 수 있지만,
  관측은 미지 코드 호출로만 일어나고 그 직전에 실체화하므로, 남은 차이는 프로세스 메모리 총량뿐이다.
- **할당 실패.** 영역 할당이 실패하면 CPython 이 그 할당에서 냈을 `MemoryError` 를 같은 지점에서 낸다.
- **함수 경계.** `make` 가 만든 트리를 호출자가 바로 소비하면, 호출자의 영역에 쓰는 `make` 의 변형을 따로
  만든다. 할당 지점 특수화이고, 공개 진입점(wrapper)은 늘 실체화한 객체를 돌려준다.

#### 라. 증명과 시험

- **증명(N-9 확장).** 검증기가 증명하는 것은 넷이다. 가상 객체가 영역·스택 밖으로 새지 않는다. 모든 관측
  지점 앞에 실체화가 있다. 생략한 refcount 쌍마다 살려 두는 참조가 있다. 영역 수명이 그 안의 모든 참조
  수명을 감싼다. 증명하지 못하면 N-11 경로(실객체)로 컴파일한다.
- **차등 시험.** 관측 연산을 일부러 넣은 경우를 인터프리터와 비교한다. 대상은 다음과 같다.
  - 가상 객체에 대한 `id()`, 기본 `hash`·`repr`.
  - 살아 있는 동안 부른 함수 안에서의 `gc.get_objects()` 수·순서, `gc.get_referrers`.
  - 호출 경계의 `sys.getrefcount`, `tracemalloc` 스냅샷.
  - 가상 객체와 실객체 사이의 `is`.
  - 생성 도중 `MemoryError`. 시험용 할당기 훅으로 일으킨다.
  - `__del__`·`__weakref__` 가 있는 클래스. 대상에서 빠지는지만 본다.
- **변형 시험.** 미지 호출 앞 실체화를 빼면 `gc.get_objects` 시험이 실패해야 한다. refcount 쌍의 살려 두는
  참조 조건을 빼면 해제 시점 시험이 실패해야 한다.

#### 마. 동일성을 지키려면 결정이 필요한 점 (사용자 결정, 리더 경유)

1. **GC 수집 시점.** CPython 3.12 이후 세대 수집은 GC 추적 객체 할당 수로 예약되고, 다음 eval breaker 검사에서
   실행된다. 가상 객체는 할당되지 않으므로 수집이 늦어지거나 빠진다. 그러면 **다른 곳의** 순환 쓰레기의
   `__del__`, weakref 콜백, `gc.callbacks` 가 실행되는 시점이 옮겨간다.
   - (a) 지키는 방법: 가상 객체를 만들 때마다 GC 할당 카운터를 실제 할당과 같이 올리고, 수집이 예약되면 그
     자리에서 실행한다. 둘 다 CPython 내부 구조체(비공개 API)를 쓴다. 임베디드 CPython 판이 고정이라 가능은
     하지만 판이 바뀔 때마다 다시 확인해야 한다.
   - (b) 범위 밖으로 두는 방법: 언어 레퍼런스는 수집 시점을 구현이 정하도록 허용하고(데이터 모델 §3.1),
     CPython 도 3.13→3.14 에서 증분 GC 로 바꾸며 시점이 달라졌다.
   - **결정 (2026-10-04, 사용자): (b).** GC 수집 시점은 동일성 범위에서 뺀다. 그 밖의 모든 관측은 정확히 지킨다.
2. **이미 있는 차이: eval breaker 를 검사하지 않는다(N-8 부터).** 컴파일된 코드는 루프 안에서 eval breaker 를
   보지 않는다. 그래서 긴 컴파일 루프 동안 넷이 미뤄진다: 시그널(`KeyboardInterrupt`), 예약된 GC, pending
   call, **다른 스레드로의 GIL 넘김.** 앞의 셋은 시점 차이지만, 마지막은 다른 스레드가 굶는 동작 차이다.
   루프 뒤 간선(back-edge)과 호출에서 eval breaker 를 검사하면 고쳐진다.
   **1단계 구현 (#141):** 루프와 함수 진입에서 폴링하고, 일정 횟수마다 모듈의 `lambda: None` 을 불러 CPython 자기
   eval breaker 처리를 그대로 돌린다. 배열 copy-in·전역 스냅샷을 쥔 함수가 실행 중이면 미룬다. 그 함수 안에서의
   GIL 넘기기는 2단계(#154)이고, 방식은 결정 대기(#152).
   **비용 (2026-10-17, 조용한 창, develop 대비 교대 11쌍):** fannkuch +8.2% (중앙값 1.082, 범위 1.043~1.191),
   nbody 0.995 (배열 스냅샷 함수는 폴링하지 않음; 이 측정 당시. #335(2026-10-25) 이후 스냅샷 함수도 폴링하며 폴링마다
   리스트를 되쓰고 다시 복사한다, SPEC N-8, #406). 루프 폴링을 뺀 실험판은 fannkuch 1.000 이므로 남은 비용은
   전부 짧은 안쪽 루프의 매 반복 카운트다운이다. CPython 도 모든 back-edge 에서 eval breaker 를 검사하므로 같은
   종류의 비용이고, 시그널·스레드 굶김과 3.15t 의 GC stop-the-world 차단을 고치는 대가로 받아들였다(리더 결정).
   range 루프의 묶음 폴링은 후속 이슈다. 원자료: `benchmarks/typedpython/results/2026-10-17-eval-breaker-*.json`.
3. **이미 있는 차이: 추적·모니터링.** 컴파일된 함수는 `sys.settrace`·`sys.setprofile`·`sys.monitoring`
   이벤트를 내지 않는다. 진입에서 추적이 켜져 있으면 인터프리터로 실행한다(deopt 경로 재사용).
   **구현 (#142, SPEC N-14):** 진입과 비순수 함수의 C 간 직접 호출에서 확인한다. 알려진 차이 두 가지는 SPEC N-14 에 있다.

이 셋은 N-12 이전부터 있는 경계도 포함한다. 1번이 결정되어 N-12 구현을 시작한다. 2번은 #141(1단계 완료), 3번은 #142.

#### 바. 관측을 바꾸지 않는 할당·해제·refcount 비용 (#125, 조사 2026-11-13)

**제약 (리더 경유, 2026-11-13, 오너의 상시 의도):** "All three GC options listed before are REJECTED:
per-type freelist (replaces tp_dealloc, id reuse), deferring or skipping GC tracking (gc.is_tracked /
gc.get_objects observable), batching GC allocation counts or adjusting thresholds (changes when
collections run). The rule behind it: no GIL-only features (everything must work on free-threaded
3.15t), and no change to any observable Python behaviour (gc module, ids, weakrefs, __del__ timing,
collection timing, sys.getrefcount, tracemalloc, subclassing, later class changes)."

> 이 제약의 "collection timing" 은 마.1 의 결정 (2026-10-04, 사용자: GC 수집 시점은 동일성 범위에서 뺀다)보다
> 좁다. 이 절의 후보는 둘 다 만족하도록 골랐다(수집 시점을 바꾸는 후보는 모두 뺐다). 두 문장 중 어느 쪽이
> N-12a/b 의 가상 객체에도 적용되는지는 이 조사가 정하지 않는다(리더에게 확인할 점).

**출발점.** 프로파일(`benchmarks/typedpython/results/2026-10-25-binary-trees-alloc-profile.md`, 3.15.0rc1t,
macOS arm64)은 #273 과 #371 이전 것이다. 몫은 그때의 전체에 대한 비율이고, 아래의 기대 이득은 그 몫에서 어림한
**추정**이다(측정 아님). 컴파일 함수는 `make`, `check` 그대로다(`test_class_methods.py` EXPECTED).
CPython 출처는 v3.15.0rc1 태그의 파일과 함수 이름이다.

**후보별 결론.**

1. **같은 할당 경로를 단계만 줄이기.** `PyType_GenericAlloc` (`Objects/typeobject.c`) 은
   `_PyType_AllocNoTrack` 에서 크기 계산(`_PyObject_VAR_SIZE(type, nitems+1)`, itemsize 0 이면 basicsize),
   `_PyObject_MallocWithType`, `_PyObject_GC_Link` (= `record_allocation(tstate)`, 할당 계수), 헤더 뒤 전체
   `memset`, `_PyObject_Init` (3.15t 에서는 heap type 의 참조를 `_Py_INCREF_TYPE`, 즉 스레드별 표에 센다,
   `Include/internal/pycore_object.h`) 을 하고 마지막에 `_PyObject_GC_TRACK` 한다. 고정 레이아웃 정확 타입에서
   남는 중복은 `memset` 하나다(모든 슬롯을 곧 쓴다). 공개 API `PyObject_GC_New` + `PyObject_GC_Track` 은
   `gc_alloc` (`Python/gc_free_threading.c`) 로 같은 할당기·같은 크기·같은 `record_allocation`·같은
   `_PyObject_Init` 를 거치고 `memset` 만 없다. 그래서 gc, tracemalloc, 할당 계수 어느 것도 다르지 않다.
   다만 객체의 모든 바이트를 컴파일 코드가 써야 하므로 클래스의 모든 슬롯이 필드여야 한다. 기대 이득:
   memset 17 샘플, 약 1% (추정). **하지 않음:** 이득이 작다. 직접 할당(`tp_alloc` 를 건너뛰고 헤더를 손으로
   채우기)은 비공개 API 이고, `Py_INCREF(type)` 로 바꾸면 3.15t 의 스레드별 type refcount 와 달라져
   `sys.getrefcount(Node)` 의 회계가 바뀌므로 기각.
   할당 하나에 CPython 안에서 스레드 상태 읽기가 셋 이상 있다(`gc_alloc`/`_PyObject_MallocWithType` 의 힙,
   `record_allocation`, `_Py_INCREF_TYPE`), 해제 하나에도 셋(`_Py_Dealloc` 의 trashcan 여유 확인,
   `PyObject_GC_Del` 의 `record_deallocation`, `_Py_DECREF_TYPE`). tstate 를 받는 공개 변형이 없으므로 공개
   API 로는 줄일 수 없다. 프로파일의 `_tlv_get_addr` 몫은 macOS 의 TLS 접근 방식 때문에 큰 것으로 보인다(추정).
2. **스레드 지역 객체의 refcount 피하기(3.15t biased refcounting).** `Py_INCREF` (`Include/refcount.h`) 는
   3.15t 에서 `ob_ref_local` 을 relaxed 로 읽고, immortal 이면 끝, 소유 스레드(`ob_tid == _Py_ThreadId()`,
   arm64 에서는 레지스터 읽기)면 원자 연산 없이 저장, 아니면 `ob_ref_shared` 에 원자 덧셈이다. `Py_DECREF` 도
   같고, 0 이 되면 `_Py_MergeZeroLocalRefcount` 가 `ob_ref_shared == 0` 이면 바로 `_Py_Dealloc` 한다. 이 스레드가
   만든 노드는 이미 싼 경로를 탄다. 그래서 "스레드 지역이면 refcount 를 다르게" 는 연산 하나당 더 얻을 것이
   없다. 얻을 것은 **증감 쌍 자체를 없애는 것**이고, 그 조건은 스레드 지역성이 아니라 "다른 참조가 그동안
   살려 둔다" 이다(아래 구현). 스레드 지역 증명은 슬롯 값을 빌려 읽을 때만 필요하다(나., D5, 바뀌지 않음).
3. **임시 객체 없애기(N-12a 가상 객체).** binary-trees 가 이득을 못 보는 이유: `make` 의 객체는 반환으로
   탈출하고, `check` 는 아무것도 할당하지 않는다. 두 함수가 만나는 곳은 `check(make(d))` 를 부르는 `main`
   뿐인데, 이 조사 때 `main` 은 비용 정책(#150)으로 컴파일되지 않았고(#707 부터 컴파일된다) 순수하지도 않다(`print`, `sys.argv`). 그래서 N-12b
   영역의 host 가 없고(별도 벤치 `binary_trees_region.py` 가 그 경우를 잰다), `make` 와 `check` 를 합치거나
   (`check∘make` 를 트리 없이 세기) `check` 를 호출자에 inline 하는 것도 호출 지점이 인터프리터 안이라 할
   수 없다. `main` 을 컴파일하면 벤치의 컴파일 함수 집합이 바뀌므로 이 조사의 범위 밖이다.
4. **해제를 타입의 tp_dealloc 그대로, 간접 호출만 줄이기.** 지금 경로: `Py_DECREF` →
   `_Py_MergeZeroLocalRefcount` → `_Py_Dealloc` (`Objects/object.c`: tstate 읽기, 재귀 여유가 작으면 trashcan,
   reftracer) → `subtype_dealloc` (`PyObject_GC_UnTrack`, 베이스 사슬, finalizer·weaklist 확인, `clear_slots`
   가 자식마다 `Py_DECREF`, 재추적) → `object_dealloc` → `tp_free = PyObject_GC_Del` → `_Py_DECREF_TYPE`. 간접
   호출은 둘셋이고 비용은 그 안의 일이다. 같은 일을 컴파일 코드가 하려면 비공개 API(`_PyTrash_*`,
   `_Py_DECREF_TYPE`)가 필요하고 `tp_dealloc` 를 우회하게 되어 2026-10-25 결정(미룸)의 문제와 같다. 해제
   순서를 바꾸면(예: 재귀 대신 반복) 이후 할당의 주소 재사용, 곧 `id()` 값이 달라진다. **하지 않음.**
5. **스레드 상태 몫 가운데 #273 이 남긴 것.** 컴파일 프레임마다 `tp_enter_call` 이 `PyThreadState_GetFrame`
   (`Python/pystate.c`: 프레임 객체를 얻고 `Py_XNewRef`, 호출 하나와 증감 한 쌍), `Py_GetRecursionLimit`
   (`Python/ceval.c`: `_PyInterpreterState_GET()`, TLS 읽기), `Py_EnterRecursiveCall` (TLS 읽기와 스택 주소
   비교, `pycore_ceval.h` `_Py_EnterRecursiveCallTstate`) 를, 나갈 때 `Py_LeaveRecursiveCall` (3.15 에서 빈 함수)
   을 부른다.
   - **파이썬 깊이:** 컴파일 프레임이 도는 동안 그 밑의 파이썬 프레임은 바뀌지 않는다(사이에 도는 파이썬
     코드는 쌓았던 프레임을 다 걷고 돌아온다). 그래서 wrapper 가 한 번 재고 `tp_tls` 에 "구간 깊이" 로 두고
     나갈 때 되돌리면, 프레임마다의 `PyThreadState_GetFrame` 이 없어진다. 첫 측정이 프레임 객체를 이미
     만들고 붙잡으므로 새로 생기는 프레임 객체는 없다. 기대 이득: 프로파일의 `PyThreadState_GetFrame` 83 샘플,
     약 5% (추정, #273 전 몫). **에이전트 제안, 확인되지 않음.** `tp_tls`, wrapper, 빠른 진입(#147)을 함께
     바꾸므로 이 단계에서는 하지 않았다. 다음 단계에서 구현: 4.3.3b (#412).
   - **재귀 한도:** `Py_SetRecursionLimit` 는 3.15t 에서 stop-the-world 로, GIL 빌드에서는 GIL 을 쥐고 바꾼다.
     그래서 다른 스레드는 이 스레드가 safepoint 에 닿기 전에는 바꿀 수 없다. 하지만 이 스레드 안에서는 어느
     `Py_DECREF` 든 `__del__` 을 부를 수 있고, 거기서 한도를 바꿀 수 있다. 바뀐 것을 알 공개 수단이 없으므로
     프레임마다 읽는 것을 그대로 둔다.
   - **C 스택 가드:** tstate 를 받는 공개 변형이 없다. 몇 프레임마다만 부르면 C 스택이 먼저 닿는 경우
     RecursionError 가 나는 프레임이 달라진다. 그대로 둔다.
6. **기각된 것(위 제약).** 타입별 freelist, GC 추적 늦추기·생략, 할당 계수 묶기·임계값 조정. 참고로 3.15t 는
   이미 스스로 할당 계수를 스레드별로 묶는다(`record_allocation`, `LOCAL_ALLOC_COUNT_THRESHOLD` 512). 이것은
   CPython 자신의 동작이고 컴파일 코드는 그대로 따른다.

**구현한 것: 참조 옮기기와 빌린 피연산자 (#125, 에이전트 제안, 확인되지 않음).** 생성 C 에서 두 종류의 +1/-1
쌍을 뺐다. 객체·할당·GC 추적·슬롯 값은 하나도 바뀌지 않는다.

- **New 의 참조 옮기기.** `Node(make(d-1), make(d-1))` 는 인자 임시값을 `tp_new_fixed` 가 `Py_NewRef` 로
  슬롯에 복사하고 호출자가 바로 놓았다. 이제 `tp_new_fixed_move` 가 임시값의 참조를 슬롯으로 옮기고
  호출자는 임시값을 비운다(`_moved_temps`). 실패하면 아무것도 가져가지 않는다: 이미 쓴 슬롯은 반쯤 만든
  객체를 놓기 전에 NULL 로 되돌린다. 비순수 함수의 느린 경로(`tp_call`)는 그대로 복사·해제한다.
- **빌린 피연산자.** Is 의 두 쪽, FieldGet·IsExact 의 객체, C 간 Call 의 OBJ 인자가 일반 OBJ 지역이면 복사
  (`Py_NewRef` + 해제) 없이 지역 이름(`l_x`)을, None 상수면 `Py_None` 을 바로 쓴다(`_borrow_operand`,
  `_operand_release`). 지역의 자기 참조가 그 helper 가 끝날 때까지 객체를 살려 둔다. 이것은 이 프레임의
  참조이므로 다른 스레드가 무엇을 해도 그렇다. IR 에는 대입식이 없어서 지역은 문장 경계에서만 바뀌고,
  그래서 helper 가 돌 때 읽는 지역은 피연산자를 평가할 때의 지역과 같다. 슬롯 **값**은 여전히
  `tp_field_get` (`PyMember_GetOne`) 으로 새 참조를 잡는다(D5 그대로).
- **관측되지 않는 근거.** 뺀 쌍은 모두 "다른 참조가 그동안 살려 두는 객체의 +1 뒤 -1" 이고, 그 사이에는 이
  스레드에서 코드가 돌지도 safepoint 에 닿지도 않는다(New 의 근거는 위 #371 과 같다). 같은 스레드는 그 사이를
  볼 수 없다. 다른 스레드(3.15t)가 그 사이에 `sys.getrefcount` 를 읽을 수 있었다면, 이제 읽는 값은 원래
  실행에서도 그 창 밖에서 읽었을 값이다. 그래서 새 실행의 관측은 원래 실행에서 가능한 관측의 부분집합이다.
  호출 경계의 refcount, `gc.is_tracked`, `gc.get_objects`, `tp_traverse` 가 보는 슬롯, weakref, `__del__`
  순서, `id()` 는 변하지 않는다. 인터프리터 쪽 근거: 3.15.0rc1t 의 `dis` 로 `check` 를 보면 이 피연산자들이
  모두 `LOAD_FAST_BORROW` 다(2026-11-13 관측). 인터프리터도 여기서 증감하지 않는다.
- **양.** binary-trees 의 `check` 한 번에 8쌍(FieldGet 의 `node` 2, Is 의 지역 2와 None 2, 재귀 인자 2),
  `make` 의 노드 하나에 2쌍(자식 두 개, 잎에서는 None 두 개)이 빠진다. 기대 이득: 프로파일의 "compiled code"
  26% 가 이 증감을 포함한다. 3~8% 로 어림한다(추정, 측정 안 함). 측정은 CI 또는 조용한 창에서 리더가 한다.
- **남은 다음 단계(에이전트 제안, 확인되지 않음):** 대입되지 않는 OBJ 매개변수의 입양(`l_x = Py_NewRef(p_x)`,
  규칙 1)도 뺄 수 있다. 호출자가 호출 내내 인자를 살려 둔다(vectorcall 규약, C 간 호출은 호출자의 지역이나
  임시값). `check` 한 번에 1쌍. 규칙 1 과 exit 블록을 바꾸므로 이 단계에서는 하지 않았다.
- **시험:** `python-multiplatform-ksp/src/test/python/test_alloc_preserving.py`. 생성 C 구조 시험 셋(구현 전
  빨강), 인터프리터와 비교하는 관측 시험(`gc.is_tracked`, `gc.get_objects`, 살아 있는 동안 `id` 유일성,
  weakref 콜백 순서, `__del__` 순서와 횟수, 뒤에 `__del__` 을 얻는 클래스, `__del__` 있는 서브클래스, 호출 경계의
  `sys.getrefcount`, 많은 호출 뒤 refcount, 4 스레드 동시 실행 뒤 refcount; 구현 전에도 초록, 보존을 지키는
  시험), 변이 시험 셋(옮긴 임시값을 또 놓기, 옮기지 않고 복사하기 `-DTP_MUTANT_COPY_MOVED`, 빌린
  지역을 놓기: 각각 refcount 나 `__del__` 시점으로 잡혀야 한다).

### 4.3.5 소유권 추론, 메모리, 인터프리터 최소 상주 (설계, 결정 2026-10-05)

사용자 질문 (2026-10-05): "GC의 동작을 smart pointer로 전환하는 컴파일러를 개발하는게 가능할까?", 그리고
CPython 의 두 약점(Rust 대비 연산 속도와 메모리 사용) 중 메모리가 지금 설계로 얼마나 풀리는가. 근거와 측정은
[`typedpython-ownership-memory.md`](../investigations/typedpython-ownership-memory.md).

**전제.** CPython 객체는 이미 객체 안에 refcount 를 둔 smart pointer 이고, GC 는 순환만 맡는다. 그래서 "smart
pointer 로 전환" 의 실제 뜻은 컴파일 타임에 소유권을 추론해 refcount 연산과 GC 부담을 없애는 것이다. GC 를
통째로 없애지는 못한다. 인터프리터와 서드파티 코드가 같은 힙을 쓰고, 사용자가 순환 구조를 만들 수 있다.

#### 가. 소유권 추론 (관측 차이 없음, 결정 불필요)

§4.3.4 의 가상 객체(고유 소유), refcount 생략(빌림), 영역 할당(영역 소유)을 함수 경계 너머로 넓힌다.

- 컴파일된 함수의 매개변수와 반환값에 **소유 이전 / 빌림** 을 추론해 붙인다. 선례는 Lean 4 의 borrow 추론,
  Koka Perceus, Lobster(런타임 refcount 연산 약 95% 제거 보고), Swift OSSA 다. 이들은 불변성이나 단일 소유자
  가정에서 이득을 얻는데, 파이썬에는 그 가정이 없으므로 이득은 증명되는 범위에 한정된다.
- **free-threaded 에서 효과가 크다.** 3.15t 에서 refcount 증감 한 쌍은 현재 스레드 소유 객체에 약 3.2 ns, 다른
  스레드가 만든 객체에 약 14.2 ns 다(실측). 다만 빌린 참조는 **스레드 지역으로 증명된 객체에만** 쓴다(#193).
- Perceus 식 제자리 재사용(refcount 1 이면 해제 대신 재사용)은 `gc.get_objects` 순서와 `tracemalloc` 에서
  관측되고, 유일 참조 판정 API 가 stable ABI 밖이라 지금은 하지 않는다.

#### 나. 메모리: 무엇이 줄고 무엇이 남는가

실측(Rust 대비, 3.15t): float 40 B 대 8 B, int 44 B 대 8 B, 실수 필드 2 개 객체 약 157 B 대 16 B, 정수 리스트
원소당 56 B 대 8 B, 빈 인터프리터 실점유 약 7.6 MB 대 Rust 빈 프로그램 RSS 1.4 MB. 지금 설계(가상 객체, 영역,
i64/f64 지역)는 **컴파일된 구간 안의 임시 값**만 줄인다. 컨테이너·전역에 사는 오래 가는 데이터와 인터프리터
바닥은 그대로다.

결정에 따라 다음을 한다.

- **스칼라 슬롯 직접 저장 (D1, D2, D3).** `@compiled` 클래스에서 `int`·`float` 로 선언된 슬롯은 객체 포인터
  대신 i64/f64 값을 객체 안에 저장한다(객체당 약 3.3 배 감소, 실측 근거는 조사 문서). 인터프리터가 읽을 때마다
  새 int/float 를 만든다.
  - **D1 (예):** 슬롯에서 읽은 정확한 `int`·`float` 값의 동일성(`is`, `id`)은 동일성 보장에서 뺀다. 언어 규격이
    불변 값의 동일성을 구현에 맡기므로 "어떤 유효한 구현과 구별할 수 없다" 는 원칙 안이다. 서브클래스 값은 대상이
    아니다.
  - **D2 (예, 조건부):** 이 클래스의 타입은 컴파일러가 `PyType_FromSpec` 으로 만든다. `__module__`,
    `__qualname__`, `__slots__`, MRO, pickle, `inspect` 결과가 원래 `class` 문과 같음을 차등 시험으로 보인다.
  - **D3 (예, 조건부):** 이 클래스의 슬롯에 넣는 값은 선언 타입을 강제한다(그 자리에서 `TypeError`). 사용자
    코드는 이미 게이트를 통과하므로 막히는 것은 타입을 어긴 외부 동적 코드다. opt-in 이 곧 동의다.
- **GC 없는 클래스 (D4, 아니오).** GC 헤더 제거는 GIL 빌드에서 객체당 16 B 를 줄이지만 3.15t 에서는 0 B 다(실측).
  유일한 대상이 3.15t 이므로 하지 않고, 그래서 상속 금지(final)도 두지 않는다.
- **타입 확정 컨테이너.** 압축 배열은 `array.array` 나 별도 opt-in 타입으로 안내한다. `list` 의 표현은 바꾸지
  않는다(동일성 위험이 가장 크다).
- **기대치.** 타입을 확정한 데이터는 Rust 의 약 1~2 배, `dict`·`str`·일반 클래스 위주의 코드는 지금 수준(3~10 배)
  이 크게 줄지 않는다. 이 문단은 추정이고, 벤치마크에 실점유 메모리 측정을 더해 기준선으로 박는다.

#### 다. 인터프리터 최소 상주

인터프리터는 갱신 가능한 코드(FastTrack), 서드파티 동적 코드, 개발 중 핫 리로드를 맡고, 그 밖에서는 바닥만
쓴다. 바닥(실점유 GIL 5.7 MB, 3.15t 7.6 MB)은 CPython 런타임이 정하고, 앱이 정하는 것은 import 다(흔한 모듈 다섯
개에 10~12 MB).

- **PEP 810 `lazy import` (결정 불필요).** 3.15 에 들어갔다. 쓰지 않는 import 다섯 개를 lazy 로 두면 3.15t RSS 가
  30.3 MB 에서 17.5 MB 로 줄었다(실측). 컴파일러가 몰래 넣지 않는다(import 시점과 부작용이 바뀐다). pythonx
  라이브러리와 생성 코드에서 적극적으로 쓴다.
- **D6 (예, 앱 배포 빌드만):** `site` 를 끈다(약 1 MB). pypackpack 이 `sys.path` 를 정하므로 할 일이 없다.
  `.pth` 처리와 `quit`/`exit` 이 사라지는 점을 문서화하고, 개발 모드는 켜 둔다.
- **D7 (예):** free-threaded 빌드는 해제한 메모리를 OS 에 돌려주지 않았다(객체 100 만 개 해제 뒤 점유 그대로,
  실측). 우리가 직접 빌드하는 FT CPython 에 플랫폼 메모리 압박(Android `onTrimMemory`, iOS 메모리 경고) 때
  mimalloc 정리를 부르는 최소 패치를 넣고 upstream 에도 제안한다.
- **D8 (지금은 아니오):** 클래스·함수 정의를 C 초기화 코드로 바꿔 인터프리터 의존을 줄이는 설계는 규모와 위험이
  크고, 같은 문제를 lazy import 가 더 싸게 줄인다.
- 효과가 작아 하지 않는 것: `-OO`(0.35~0.8 MB, `assert` 도 사라짐), deopt 원본 지연 로딩(함수 1000 개당 약
  0.4 MB), 동결 모듈 끄기(오히려 4.4 MB 증가).

### 4.3.6 리스트 매개변수 세 개 이상 (#255, 조사 기록과 제안)

**출처.**
- 이슈 #255 본문: "User decision (2026-10-17): research option (C) for the nbody regression from #209."
  같은 본문: "Until (C) is settled, (B) stays."
- **리더 결정 (2026-11-13, 리더, 코디네이터 경유):** #255 는 리스트의 `ob_mutex` 에 기대지 않는다(critical
  section API 전용으로 예약된 필드). 공개 critical section API 만 쓴다.
- 아래의 후보 판정과 (d1) 의 채택은 **에이전트 제안, 확인되지 않음**이다.

**문제.** #209 이후 리스트 매개변수가 셋 이상인 함수는 3.15t 에서 해석 실행된다. copy-in 부터 write-back 까지
모든 리스트의 잠금을 쥐어야 하는데, 공개 critical section API 는 객체 하나(`PyCriticalSection`) 또는 둘
(`PyCriticalSection2`)만 잠근다. nbody 의 `offset_momentum`(리스트 4개), `advance`·`energy`(7개)가 31배에서
1배로 떨어졌다. 기준은 동일성이다: 컴파일된 실행 하나하나가 CPython 의 어떤 interleaving 과 같아야 한다.

#### 가. CPython 3.15.0rc1 의 근거

venv 의 3.15.0rc1t 헤더와 python/cpython 의 태그 `v3.15.0rc1` 소스(설치된 `pycore_lock.h` 와 바이트 단위로 같음을
확인)에서 읽었다. 줄 번호는 그 태그 기준이다.

1. **Begin.** 빠른 경로는 mutex 를 CAS 로 한 번 잡고 스레드의 섹션 스택에 올린다
   (`Include/internal/pycore_critical_section.h:106-117`). 실패하면 `_PyCriticalSection_BeginSlow`
   (`Python/critical_section.c:20-62`): 같은 mutex 를 **맨 위** 섹션이 이미 쥐었으면 다시 잠그지 않고(29-45),
   world 가 멈춰 있으면 잠그지 않고(46-54), 아니면 새 섹션을 먼저 올리고 `PyMutex_Lock` 으로 기다린다(55-60). 두
   객체는 주소 순으로 잡고(`pycore_critical_section.h:163-170`), 느린 경로는 첫 mutex 를 쥔 채 둘째를 기다린다
   (`critical_section.c:91-101`).
2. **Detach 와 중단.** `PyMutex_Lock` 은 기다릴 때 스레드 상태를 놓는다(`Python/lock.c:654-656`;
   `Python/parking_lot.c:328-337`). 놓을 때 활성 섹션 전부를 풀고(`Python/pystate.c:2285-2296`,
   `critical_section.c:106-130`), 다시 붙을 때 **맨 위 하나만** 다시 잡는다(`pystate.c:2269-2273`,
   `critical_section.c:132-165`). 그래서 세 번째 섹션을 중첩하면 경합 때 바깥 둘이 풀린 채 남는다
   (`Include/critical_section.h:16-22`: "This API does not provide a way to lock more than two objects at once").
3. **섹션 구조체는 비공개.** "the contents of the structures are private"
   (`Doc/c-api/synchronization.rst:225-232`, `Include/critical_section.h:39-40`). 스레드의 섹션 스택
   (`PyThreadState.critical_section`)을 읽는 공개 함수는 없다. `PyMutex_IsLocked` 는 잠겼는지만 알려 주고 누가
   쥐었는지는 모른다. 3.14 의 `PyCriticalSection*_BeginMutex` 도 mutex 둘까지다
   (`Include/cpython/critical_section.h:38-42`).
4. **`ob_mutex`.** 문서: "reserved for use by the critical section API ... Do not lock it directly with
   `PyMutex_Lock`" (`Doc/c-api/structures.rst:58-66`, `Doc/howto/free-threading-extensions.rst:391-410`).
5. **잠그는 CPython 연산과 잠그지 않는 읽기.** `PyList_SetItem` 은 리스트의 섹션을 연다
   (`Objects/listobject.c:454-479`). `list + list` 는 두 리스트를 함께 잠근다(`listobject.c:813`). `list.sort` 는
   key 를 부르는 동안 리스트의 섹션을 쥐고 리스트를 비워 둔다(`listobject.c:2925`, 2993). 원소 읽기
   `PyList_GetItemRef` 는 잠그지 않는 원자적 읽기이고(`listobject.c:354-379`, 405-419), 인터프리터의 `a[i]` 가 바로
   그 읽기다(`Python/bytecodes.c:1148-1151`). dict 읽기는 실패 경로에서 dict 의 섹션을 연다
   (`Objects/dictobject.c:1647-1660`). `len` 은 원자적 길이 읽기다(3.15t `Include/cpython/listobject.h:30-36`).

#### 나. 앞선 조사: `ob_mutex` 를 쓰는 방안 (리더 결정으로 제외)

- **원안 (C), `PyMutex_Lock(&list->ob_mutex)` 를 주소 순으로: 건전하지 않다.** 호출자 섹션이 쥔 리스트
  (`lst.sort(key=lambda v: f(lst, b, c))`)에서 자기 교착한다: 기다리며 놓을 때 SuspendAll 이 그 섹션을 풀고, 다시
  붙을 때 Resume 이 같은 mutex 를 잡으려 한다. 공정성 handoff 로 mutex 가 이미 우리 몫이면 그 Resume 은 영원히
  기다린다(`critical_section.c:113`: 비활성 맨 위 섹션은 다시 풀지 않는다). 또 직접 쥔 채 기다리면 Resume 이 호출자
  섹션의 mutex 를 주소 순서와 무관하게 잡아 순환이 생길 수 있고, write-back 의 `PyList_SetItem` 이 자기 스레드를
  기다린다.
- **변형 (C'), 섹션 하나 + 나머지는 `ob_mutex` 시도만 (커밋 89e9bfae):** 위 결함은 피했지만 `ob_mutex` 를 문서의
  "reserved" 를 넘어 쓴다. 리더 결정(2026-11-13)으로 제외했고 코드에서 지웠다(`ob_mutex`, `PyMutex` 비트를 직접 쓰는
  곳이 남아 있지 않다).

#### 다. 공개 API 만으로 본 후보와 판정

- **(a) copy-in 전에 섹션을 중첩해 잡고, 하나도 중단되지 않았음을 확인: 불가.** 확인하려면 섹션 태그(`_cs_prev`
  의 INACTIVE 비트)나 스레드의 섹션 스택을 읽어야 하는데 둘 다 비공개다(위 3). 중단은 우리가 기다리는 순간(Begin
  의 느린 경로)에 일어나므로 시점을 피할 수도 없다(위 1, 2).
- **(b) 낙관적 검증: 리스트마다 자기 섹션 안에서 copy-in 하고 읽은 항목의 강한 참조를 쥔 뒤, 커밋 때 읽은 칸의
  동일성을 다시 보고 write-back: 일반적으로 건전하지 않다.**
  - 커밋이 원자적이지 않다. 섹션은 둘까지라, 세 리스트 이상에 쓰는 함수의 write-back 은 리스트별로 나뉜다. 예:
    `a[0] = 1; b[0] = 1; a[0] = 2`. 인터프리터에서 다른 스레드가 볼 수 있는 상태는 (0,0), (1,0), (1,1), (2,1) 이다.
    a 를 먼저 커밋하면 (2,0) 이, b 를 먼저 커밋하면 (0,1) 이 보인다. 둘 다 CPython 이 만들지 않는 상태이고,
    `a + b`(두 리스트를 함께 잠근다, 위 5)나 2 리스트 컴파일 함수가 그것을 관측한다. 어떤 커밋 순서도 이것을 막지
    못한다. 쓰는 리스트가 둘 이하면 `PyCriticalSection2` 하나로 원자적으로 커밋할 수 있다.
  - 읽기 검증에는 한 순간이 필요하다. 쓰기와 프로그램 순서로 섞인 읽기는 커밋 순간의 값이어야 하는데, 커밋에서
    잠글 수 없는 리스트는 그 순간에 볼 수 없다. 커밋 전과 후에 같은 객체를 다시 보는 것(double collect)은 ABA 를
    막지 못한다: 다른 스레드가 `t = r[0]; r[0] = 5.0; r[0] = t` 로 같은 객체를 되돌릴 수 있고, 리스트에는 공개
    버전 번호가 없다.
  - 그러니 (b) 가 건전한 경우는 쓰기 구간 동안 손대는 리스트가 둘 이하인 경우뿐이고, 그것은 (c) 의 특수 경우다.
- **(c) 컴파일 타임에 리스트를 읽기 전용/쓰기 전용으로 나누거나 함수를 나눠 한 번에 섹션이 둘 이하가 되게: 쓰는
  함수에는 지금 기반으로 불가.**
  - 읽기 전용이라도 여러 리스트를 한 순간에 copy-in 할 필요는 남는다. 반례: 다른 스레드가 `a[1] = 1` 다음
    `b[0] = 1` 을 하고, 프로그램이 `a[0]`, `b[0]`, `a[1]` 순으로 읽는다. a 를 t1 에, b 를 t2 > t1 에 따로 copy-in 하면
    (`b[0]` = 1, `a[1]` = 0) 을 볼 수 있는데, 인터프리터는 `b[0]` 에서 1 을 보면 뒤의 `a[1]` 에서도 1 을 본다.
  - 함수를 프로그램 지점에서 구간으로 나누고(각 구간이 리스트 둘 이하), 경계에서 write-back 하고 다시 copy-in 하는
    것은 #152 의 poll 과 같은 논리로 건전하다. 하지만 경계에서 리스트가 바뀌었으면(길이, 원소 타입) 그 지점에서
    인터프리터로 넘어가야 하고, 효과 뒤에는 deopt 할 수 없다. 지금 OSR 출구는 루프 poll 지점에만 있다. 임의
    문장 지점의 연속(continuation)이 생기기 전에는 쓰는 함수에 쓸 수 없다(nbody `advance` 는 안쪽 루프 한 바퀴가
    일곱 리스트를 모두 건드린다).
- **(d1) 순수 함수: copy-in 없이 원소마다 공개 API 로 읽기: 건전하다 (채택, 에이전트 제안, 확인되지 않음).**
  - 순수 함수는 리스트를 읽기만 한다. 각 `a[i]` 를 `PyList_GetItemRef`(인터프리터의 읽기 그 자체, 원자적, 위 5)
    한 번으로, IR 의 프로그램 순서대로(문장마다 임시 변수에 순서대로 emit) 읽는다. 음수 색인은 그 읽기 때의 길이로
    센다(인터프리터와 같음). `len(a)` 는 그 지점의 길이다. 이 실행은 인터프리터의 읽기를 같은 순서로 하는 것이므로
    다른 스레드의 연산이 읽기 사이 어디에 끼든 그 interleaving 과 같다. 잠금을 쥐지 않으므로 교착도, 호출자 섹션
    문제도, stop-the-world 지연도 없다.
  - 원소 타입이 다르면(다른 스레드가 int 를 넣었다) deopt 한다. 순수 함수는 아직 아무 효과도 내지 않았으므로
    해석 실행으로 다시 하는 것이 그대로 한 실행이다. 리스트가 줄었으면 그 지점에서 인터프리터와 같은
    `IndexError("list index out of range")`. 길이가 호출 중 바뀔 수 있으므로 증명된(검사 없는) 색인은 쓰지 않는다.
  - 조건(verifier `verify/array-direct`, cgen 도 다시 거절): entry global 없음(입구에서 한 번 읽은 전역과 나중의 원소
    읽기가 어떤 순서와도 안 맞을 수 있다, 위 (c) 의 반례와 같은 꼴), 버퍼 매개변수 없음, 리스트 매개변수의
    `a[:]` 없음(한 순간의 사본이 필요), 병렬 루프 없음(작업자는 Python API 를 쓰지 않는다).
  - 리스트 하나, 둘의 경로는 그대로다: 같은 입력에 develop 과 바이트 단위로 같은 C 를 만든다(생성 C 비교로 확인).
  - **비용(측정 전):** 읽기마다 함수 호출 하나와 참조 증감 한 쌍이다. copy-in 경로보다 느리고, 얼마나 빠른지는 CI
    측정을 기다린다.
- **(d2) 쓰는 함수의 원소별 접근: 구현했다 (에이전트 제안, 확인되지 않음; 코디네이터의 설계를 구현).** 앞에서는
  효과 뒤의 읽기가 다른 타입을 만나면 그 지점의 연속이 없어 불가였다. 바 의 5 의 문장 출구가 생겨서 그것을 쓴다.
  - **접근.** `ir.direct_writer` = 리스트 매개변수 셋 이상, 효과 있음. copy-in, critical section, snapshot 이
    없다. 읽기는 (d1) 과 같은 `tp_list_ld_*`, 저장 `a[i] = v` 는 `tp_list_st_*`: 새 float / int 를 먼저 만들고, 음수
    색인을 그 순간의 길이로 고친 뒤 `PyList_SetItem`(리스트 자신의 섹션 안에서 범위를 보고 release store, 실패해도
    참조를 훔친다). 범위 밖은 인터프리터와 같은 `IndexError("list assignment index out of range")`. `a[i] op= e` 는
    읽기, 계산, 저장이고 색인은 한 번 계산한다(인터프리터에서도 원자적이지 않다). 이것은 인터프리터의 공유 읽기와
    쓰기를 같은 순서로 하는 것이므로, 다른 스레드의 연산이 그 사이 어디에 끼든 CPython 이 만드는 interleaving 이다.
    같은 리스트를 두 번 넘겨도(별칭) 연산이 리스트에 바로 가므로 특별한 처리가 없다.
  - **나가기.** 효과 뒤에는 호출 전체를 deopt 할 수 없다. 그래서 읽기가 다른 타입의 원소(또는 i64 밖의 int)를 만나면,
    실행 중인 문장의 문장 출구로 나간다: 그 문장을 처음부터 해석 실행으로 다시 하고 함수의 나머지를 이어 간다. 첫 효과
    전이라도 같은 길 하나만 쓴다(호출 전체 deopt 를 두지 않는다). 순수 함수(d1) 는 deopt 그대로다. 출구 꼬리는 IR 문장마다
    하나를 그 문장 뒤에 두고 읽기들이 `goto` 로 간다(읽기마다 꼬리를 두면 nbody 의 생성 C 가 7070 줄, 공유하면 6305 줄;
    대부분은 모듈 소스에 붙는 연속의 파이썬 소스다). 효과가 있고 리스트를 쥔 함수(바 의 5)의 C 는 바뀌지 않는다.
  - **문장마다의 규칙 (verifier `verify/array-direct`, `_stmt_exit_problem`; cgen 은 `_stmt_exit` 에서 다시 보고
    CGenError).** 나갈 수 있는 노드(`resume.exit_nodes`: Call, 리스트 매개변수의 원소 읽기, Unbox)를 스스로 계산하는
    IR 문장 T(원래 문장 S)마다: (1) S 에 문장 출구가 있다(`resume.exit_problem`); (2) T 의 노드에 효과나 사용자 코드가
    없다, Call 은 순수 callee 만; (3) S 의 IR 이 T 앞에서 한 일은 연속이 받지 않는 이름의 Assign(임시 변수)뿐이다. cgen
    은 방출 순서로 "S 가 이미 저장했거나 받는 지역을 묶었다"(`_commits`)를 적어 두고, 그 뒤 S 의 출구를 만들라고 하면
    CGenError 를 낸다. 즉 각 원래 문장에서 나갈 수 있는 노드는 모두 그 문장의 첫 효과 전, 연속이 받는 지역의 대입 전에
    계산된다. 왜 유효한가: S 가 나가기 전에 한 일은 읽기와 순수 계산뿐이고 그 결과는 버린다. 다시 하는 읽기는 다른
    스레드의 연산이 S 의 시작 뒤에 낀 interleaving 이다. 앞의 문장들의 저장은 이미 리스트에 있다.
  - **문장 종류별.** Assign / 주석 붙은 Assign(`dx: float = x[i] - x[j]`), AugAssign(`px += vx[i] * mass[i]`),
    StoreIndex(`vx[0] = -px / SOLAR_MASS`, `vx[i] -= dx * mass[j] * mag`: 값, 색인, 저장이 마지막), Return, 식 문장,
    `if` / `while` 의 시험, `for` 의 `range` 경계: 구조상 받음(저장이나 묶기가 그 문장에서 CPython 이 하는 마지막
    일이다). 같은 원래 문장의 IR 에서 저장 뒤의 IR 문장이 나갈 수 있는 노드를 가지면 거절(프론트엔드는 만들지 않는다,
    손으로 만든 IR 시험). 거절: 효과가 있는 callee 의 Call(규칙을 세울 수 있으나 프론트엔드가 만들지 않으므로 받지
    않았다), 호출 트리에 entry global 이 있는 callee(그 callee 는 입구에서 한 번 읽는다: 아 의 #414 와 같은 꼴, 넘겨 줄
    호출자 snapshot 도 없다), 버퍼 매개변수, 리스트 매개변수의 `a[:]`, 병렬 루프(원소별 리스트는 경계를 증명하지 않으므로
    프론트엔드의 IR 에서는 병렬 루프가 생기지 않고 `parallel=True` 도 순차로 컴파일된다; 선언된 `par` 는 거절), 문장 연속이
    없는 문장(`resume.exit_problem`: 루프 else, try, with, match 안, 대응 없는 지역), 가상 객체와 영역(`osr_problem`;
    리스트 함수에서는 array-open 이 먼저 막는다).
  - **모듈 전역 (`offset_momentum` 의 `SOLAR_MASS`).** 이런 함수에는 entry global 이 없다(입구에서 한 번 읽은 값은 뒤의
    공유 읽기와 맞지 않을 수 있다, 아). 프론트엔드는 impure 모드에서 리스트가 셋 이상이면 entry global 후보인 이름을
    `Unbox(Global(name))` 으로 낮춘다(가장 작은 변경: `_Lowerer.name` 한 곳). cgen 은 그 자리에서 LOAD_GLOBAL 처럼
    읽는다(전역 캐시 `tp_gcache_global`: 모듈 dict, 다음 builtins; 잠근 리스트가 없으므로 dict 섹션에서 기다려도
    무해). 이름이 없거나(NameError) 다른 타입이면 문장 출구로 나가고, 인터프리터가 NameError 를 내거나 그 타입으로
    계산한다. 비용(측정 전): 쓰임마다 epoch 비교와 캐시 hit 의 참조 증감, 캐시가 비면 dict 조회 한 번.
  - **오류.** 인터프리터도 그 연산에서 내는 오류(읽기·저장의 IndexError, ZeroDivisionError, math domain error)는
    앞의 저장 뒤에 그 자리에서 낸다. 다른 impure 함수와 같은 방식이다.
  - **eval breaker.** snapshot 이 없으므로 리스트 없는 함수처럼 poll 한다(입구의 `tp_poll`, 루프의 chunk poll). poll
    에는 연속이 필요 없다. 문장 출구의 문맥 `tp_my` 는 poll 이 파이썬 코드를 돌리기 전에 입구에서 받는다. fast twin
    은 연속을 부르는 동안 자기 트리의 프레임을 센다(`tp_depth_py_begin`).
  - **비용(측정 전).** 읽기마다 `PyList_GetItemRef` 와 참조 증감, 저장마다 객체 하나와 `PyList_SetItem` 하나. nbody
    `advance` 의 안쪽 루프는 읽기 18 번과 저장 6 번이다. copy-in 경로보다 느리고, 해석 실행보다 얼마나 빠른지는 CI
    측정을 기다린다. 모듈 import 때 연속 수만큼 파이썬 소스를 컴파일한다(nbody: `advance` 의 루프 연속 4 개와 문장 연속 12 개, `offset_momentum` 의 1 개와 6 개).

#### 라. 판정과 결과

- 셋 이상의 리스트에 **쓰는** 함수는 (d2) 로 컴파일된다(에이전트 제안, 확인되지 않음). 앞에서는 (B) 그대로 해석
  실행이었다.
- **순수** 함수는 (d1) 로 컴파일된다. nbody: `energy`, `advance`, `offset_momentum` 이 컴파일된다
  (`test_class_methods.py` 의 EXPECTED). 다른 네 벤치마크의 컴파일 함수 집합과 생성 C 는 바이트 단위로 같다
  (binary_trees, fannkuch, spectral_norm, wordfreq; front end + verifier + cost + cgen 을 이 변경 전후에 돌려 비교).
  nbody 의 생성 C 는 704 줄에서 6305 줄이 되었고 `clang -fsyntax-only` 를 통과한다. 속도는 측정 전이다.
- 시험(`test_free_threaded.py`, d1): 순수 3·7 리스트 함수의 컴파일, 인터프리터와 같은 결과(빈 리스트, 별칭, 다른 타입
  원소의 deopt, 리스트가 아닌 인자, 짧은 리스트의 IndexError); entry global 이 있는 순수 3 리스트 함수는 해석 실행;
  프로그램 순서 시험(쓰는 스레드가 `c[0]` 다음 `a[0]` 을 쓰고, `a[0]`, `c[0]` 순으로 읽는 함수가 늘 `c[0] >= a[0]` 을
  본다); 동시에 int 와 float 를 바꿔 넣어도 결과가 늘 인터프리터의 것; `list.sort` key 에서 부르기. 변형 시험: 읽기
  순서를 바꾼 변형(`race_mutant`, CI 기본 실행 밖)과 원소 타입 검사를 뺀 런타임(결정적, CI 에서 실행)이 잡혀야 한다.
  옵션 (A) 변형은 3 리스트 쓰기 경로가 없어져 대상이 없으므로 지웠다.
- 시험(`test_direct_write.py`, d2): 프론트엔드(nbody 꼴의 함수, 전역의 `Unbox(Global)`), verifier 의 수락과 거절
  (`a[:]`, 선언된 병렬 루프, 버퍼, entry global 이 있는 callee, 효과 있는 callee, 연속 없는 문장, 손으로 만든 IR 에서
  저장 뒤의 읽기), cgen 의 CGenError, resume 의 차분 시험(쓰는 문장마다; 문장을 건너뛰는 변형 연속이 잡힘), 생성 C 의
  구조(잠금·copy 없음, 읽기와 저장이 원래 순서의 `tp_list_ld_*` / `tp_list_st_*`, 다른 타입은 문장 출구, 전역은 쓰는
  자리에서 읽음, poll), 그리고 컴파일한 확장의 동작(CI): 모든 위치에 심은 다른 타입 원소, 부분 효과 뒤의 IndexError,
  전역의 재바인딩·삭제·다른 타입, 별칭, 빈 리스트, 음수 색인, callee 넘침, nbody 전체, 프로그램 순서 스레드 시험, 결정적
  변형 둘(문장을 건너뛰는 연속, 타입 검사 없는 읽기). 컴파일이 필요한 시험은 이 글을 쓴 에이전트가 돌리지 않았다
  (AGENTS.md 10).

#### 마. 오너 결정이 필요한 점

1. (d1) 을 받아들일지(에이전트 제안). 받아들이지 않으면 순수 함수도 (B) 로 돌린다(`ir.direct_lists` 하나).
2. (d2) 를 받아들일지(에이전트 제안): 쓰는 함수의 원소별 저장과 문장 출구, 그리고 그 함수에서 모듈 전역을 쓰는
   자리에서 읽는 것. 받아들이지 않으면 `ir.direct_writer` 인 함수를 다시 해석 실행으로 둔다.
3. 순수 (d1) 함수도 전역을 쓰는 자리에서 읽을지(지금은 entry global 이 있으면 해석 실행). 같은 `Unbox(Global)` 로
   가능하고 deopt 는 아직 효과가 없을 때만 일어난다.
4. (c) 의 구간 나누기는 이제 필요 없다(d2 가 nbody `advance` 를 푼다).

#### 바. 리스트 하나, 둘의 창 안에서 기다리는 연산 (#390)

**출처.** 이슈 #390 (#255 조사 중 읽어서 발견). 아래의 판정 근거는 CPython 소스와 생성 C 를 읽은 것이고, 수정 방식과
거절 범위는 **에이전트 제안, 확인되지 않음**이다. 지킨 제약: GIL 전용 기능 없음, Python 동작 변화 없음, 공개 critical
section API 만 씀(리더, 2026-11-13).

**판정: 결함이 있다(읽어서 확인, 실행으로는 아직 보지 못함).** 줄 번호는 `v3.15.0rc1`.
- 창 안에서 다른 잠금을 기다리면 섹션이 풀린다. `PyMutex_Lock` 은 `_PY_LOCK_DETACH` 로 기다리고
  (`Python/lock.c:656`, `Python/parking_lot.c:328-337`), detach 는 활성 섹션을 모두 푼다(`Python/pystate.c:2290-2292`,
  `Python/critical_section.c:109-131`). 중첩 섹션의 느린 경로는 새 섹션을 먼저 올리고 기다린다
  (`critical_section.c:55-59`). 다시 붙으면 맨 위 섹션만 다시 잡고(`pystate.c:2269-2273`), 바깥 섹션은 안쪽이 끝날 때
  다시 잡힌다(`Include/internal/pycore_critical_section.h:129-137`). 그 사이에 다른 스레드가 리스트에 쓸 수 있고,
  write-back 이 그 값을 copy-in 때의 값으로 덮는다.
- develop(9376f96a)의 생성 C 에서 창 안에 있던 대기 지점:
  1. **wrapper 의 entry global 읽기**: `tp_cs_begin` 과 copy-in 다음에 `tp_global` → `PyDict_GetItemRef`. 잠금 없는
     읽기가 값의 참조를 못 얻으면(다른 스레드가 만든, 공유 refcount 0 인 객체, 또는 동시 변경) dict 의 섹션으로
     떨어진다(`Objects/dictobject.c:1647-1660`). 이 스레드가 처음 읽는 공유 안 된 dict 도 섹션을 잡는다
     (`dictobject.c:1391-1403`). 이름이 모듈에 없으면 builtins dict 도 같다.
  2. **snapshot poll 의 entry global 다시 읽기**(#152): 리스트 섹션을 다시 잡은 뒤 `tp_global`. 1 과 같다.
  3. **callee 의 entry global**: Call 지점에서 `tp_global`(`_read_entry_global`). 1 과 같다.
  4. **OBJ `Global` 읽기**: 캐시가 비면 `tp_gcache_fill` 이 모듈·builtins dict 의 섹션을 잡는다. `IsExact`
     (`tp_class_global_ok` 의 dict 섹션), `CheckMethod`(클래스 dict 조회)도 같은 종류다.
  5. **redo Call**: `tp_cg_redo` 가 모듈 dict 섹션에서 deopt 카운터를 올리고(경합하면 대기), 해석 함수를 부른다.
     해석 코드는 eval breaker 에서 stop-the-world 요청에 detach 하고(`Python/ceval_gil.c:1362-1367`), GC 의
     finalizer 나 추적 함수 같은 사용자 코드가 아직 write-back 안 된 리스트를 볼 수도 있다.
  6. 드문 경우: write-back 의 `PyList_SetItem` 이 다른 스레드 소유 원소를 decref 할 때 `_Py_brc_queue_object` 가
     bucket mutex 를 `PyMutex_Lock` 으로 잡는다(`Python/brc.c:67`, 경합해 park 하면 detach). 영향을 받는 impure 함수의
     Call 앞 `tp_traced` 는 `sys.monitoring` 버전이 바뀐 직후 한 번 `tp_mon_scan`(import, 속성 조회, 호출)을 한다.
  copy-in 의 `malloc`·unbox, Box 할당, 리스트 섹션 안의 `PyList_SetItem` 재진입(맨 위 섹션이 같은 mutex 라 건너뜀,
  `critical_section.c:31`)은 기다리지 않는다.
- 결정적 재현 방법(시험): 한 스레드가 모듈 dict 의 섹션을 쥔다(dict setitem 은 섹션 안에서 key 의 `__hash__` 를
  부르고, 그 `__hash__` 가 붙은 채 돈다, `dictobject.c:2784-2790`). entry global 값은 다른 스레드가 만든 새 int 라
  잠금 없는 읽기가 실패한다. 이때 쓰는 스레드의 `a[1] = 99; a[0] = 99` 가 지나가고, write-back 뒤 `a == [G1, 99, 0]`
  이 남는다. 어떤 interleaving 도 만들지 않는 결과다(시험 `test_list_window_does_not_wait_for_the_module_dict`).

**수정 (에이전트 제안, 확인되지 않음).**
- 1, 2: 리스트를 쥔 함수의 entry global 은 리스트 섹션 **전에** 읽는다. `tp_eg_snapshot` 이 모듈 dict 의 섹션 안에서
  `tp_globals_epoch` 와 함께 모듈 dict 만 조회한다(그 섹션을 이미 쥐었으므로 dict 의 대체 경로는 기다리지 않는다,
  `critical_section.c:31`). watcher 는 같은 잠금 안에서 저장 **전에** epoch 를 올리므로(`dictobject.c:2009`,
  `tp_class_global_ok` 와 같은 논리) 값과 epoch 는 한 순간의 것이다. copy-in 뒤 `tp_eg_current` 로 epoch 가 그대로임을
  확인하면 그 값은 리스트 섹션 안의 그 순간에도 현재 값이다. 바뀌었으면 deopt(아직 아무 효과 없음). 그 이름들은
  `tp_watch_names` 에 들어가고, watcher id 가 없는 모듈에서는 늘 deopt 한다(속도만 다르다). poll 도 같은 순서로
  다시 읽는다. 리스트를 쥐기 전에 읽은 뒤 검증 없이 쓰면 새 이상이 생긴다(다른 스레드의 `G = 1; a[0] = 1` 에서
  옛 G 와 새 a[0] 을 함께 보는 실행): 그래서 epoch 검증이 필요하다.
- 3: 호출자가 같은 이름·타입의 entry global 을 가진 경우(verify `covers`)는 호출자의 snapshot 값을 넘긴다(다시
  읽지 않는다). 아닌 경우와 4 는 리스트를 쥔 함수의 호출 트리에서 거절한다(`verify/array-wait`, cgen
  `_window_wait`). 다섯 벤치마크의 컴파일 함수 집합과 생성 C 는 바뀌지 않는다(바이트 단위로 확인).
- **5 (redo Call): 문장 출구로 고쳤다 (에이전트 제안, 확인되지 않음; 코디네이터의 설계를 구현).** spectral_norm
  `mul_av`·`mul_atv` 는 리스트 둘을 쥔 채 `eval_a` 를 Call 로 부른다. 앞에서는 callee 가 deopt 를 알리면(`tp_s == 1`:
  i64 넘침, 클래스 검사, impure 호출자의 추적 검사) 창 안에서 `tp_cg_redo` 로 해석 callee 를 불렀다. 해석 프레임은 eval
  breaker 에서 stop-the-world 요청에 detach 하고(`Python/ceval_gil.c:1362-1367`), detach 는 섹션을 푼다(위 근거와 같은
  줄). GIL 빌드에서는 해석 코드가 copy 가 살아 있는 동안 GIL 을 넘긴다. 둘 다 다른 스레드의 리스트 쓰기를 copy 가
  덮거나 copy 의 낡은 값을 읽게 해, 어떤 interleaving 과도 맞지 않는다.
  - **수정: 문장 출구(statement exit).** #152 의 OSR 출구를 "루프 한 바퀴의 처음"에서 "문장의 처음"으로 넓혔다.
    효과가 있고 리스트를 쥔 함수의 Call 이 `tp_s == 1` 을 받으면 redo 하지 않고: 리스트를 `tp_*_array_exit` 로
    write-back 하고(GIL 빌드의 dirty 칸, 섹션이 끝나기 전, Python 코드가 돌기 전. free-threaded 빌드는 저장마다 이미
    write-through, 위 사), 섹션을 끝내고, 그 Call 을 담은 원래 문장을 처음부터 다시 실행하는 연속
    `__tp_resume_<f>_s<k>`(resume.py)를 부른다. impl 은 poll 출구처럼 2 를 돌려주고 `tp_my->result` 를 둔다. 두 출구는
    꼬리 하나(`cgen._osr_leave`)를 쓴다: wrapper 의 `exits` 는 다시 돌지만 copy 는 이미 비었고 `tp_cs_end` 는 멱등이라
    두 번 write-back 하거나 두 번 풀지 않는다. 연속은 callee 를 모듈 전역(compiled wrapper)으로 다시 부르고, 그
    wrapper 가 창 밖에서 deopt 를 세고 해석 실행한다(`__typedpython_deopts__` 는 앞과 같은 수: 넘치는 호출마다 하나).
    GIL·free-threaded 빌드가 같은 경로다. 순수 함수는 그대로다: deopt 가 wrapper 까지 올라가고 wrapper 가 write-back
    뒤에 호출 전체를 redo 한다. cgen 은 문장 출구 없는 창 안 redo 를 만들라고 하면 CGenError 를 낸다.
  - **연속.** 문장 S 의 연속 = S 의 사본, S 뒤의 같은 블록 문장들, 감싸는 루프마다(안쪽부터) 현재 바퀴의 나머지와
    남은 바퀴, 가장 바깥 루프 뒤의 문장들. 매개변수 규약은 루프 연속과 같고, 감싸는 루프만 숨은 상태를 갖는다. `for`
    문장 S 는 `range` 경계를 다시 계산하고(경계는 문장 시작에 한 번 계산된다) 그 변수는 보통 지역이다. `while` 문장
    S 는 시험을 다시 계산하므로 루프 연속과 같다(바퀴마다 다시 시작하므로 몸통에서 처음 묶인 지역도 넘긴다). S 는 루프
    지점과 같은 규칙으로 닿아야 한다(평범한 if/for/while 만, 루프 else·try·with·match 안이 아님). 연속은 원래 파일, 줄,
    함수 이름을 지킨다.
  - **문장 위치(IR 과 AST 의 대응).** IR 문장마다 `ir.Stmt.stmt` = 원래 소스 문장 번호(`resume.statements` 순서,
    함수 자신의 문장 전위 순회)를 둔다. front end 의 `block` 이 문장의 임시 변수 Assign 까지 붙인다(시험에 임시 변수가
    필요한 `while` 의 합성 If·Break 는 그 while 의 번호). 같음·hash·repr 에는 들어가지 않으므로(`compare=False`) IR 을
    비교하는 단계(verify 의 재계산, cost, taint, rebinding, 영역, 병렬 루프)는 그대로이고 `dataclasses.replace` 가
    유지한다. taint 가 덧붙이는 플래그 Assign 도 같은 번호를 받는다. resume 은 번호가 AST 와 맞는지(종류, 순서가 줄지
    않음) 보고, 안 맞으면 문장 연속을 만들지 않는다(그러면 verifier 가 거절). 기각한 대안: `ir.Call` 에만 번호(그
    문장의 임시 변수가 어디서 시작하는지 verifier 가 볼 수 없다), id 로 잇는 별도 표(verify 가 노드를 새로 만들면 끊김),
    IR 과 AST 를 구조로 맞추기(임시 변수와 while 재작성에 약함), 문장을 감싸는 새 IR 노드(문장을 걷는 모든 단계가
    배워야 함). incremental cache(SPEC N-10)의 키에는 컴파일러 소스 트리의 hash(`pipeline.COMPILER_VERSION`)가
    있으므로 이 변경 뒤에 옛 C 가 나오지 않는다.
  - **건전성 조건 (`verify/array-wait` 확장, `verify._stmt_exit_problem`).** 효과가 있고 리스트를 쥔 함수에서 Call 을
    스스로 계산하는 IR 문장 T 마다(번호 k = 원래 문장 S): (1) S 에 문장 출구가 있다(`resume.exit_problem`: 함수에 OSR
    출구가 있고(병렬 루프·연속 없는 루프·객체 루프·대응 없는 지역이 없음), S 의 연속이 있고, 그 매개변수 모두에 C 값이
    있다); (2) T 가 계산하는 노드에 효과나 사용자 코드가 없다(순수 callee 의 Call 만. impure 로 선언된 callee 는 그것이
    T 의 유일한 Call 일 때만: 그 deopt 신호는 첫 효과 전, 입구 guard 나 호출자의 추적 검사에서만 온다); (3) S 의 IR 이 T
    앞에서 한 일은 임시 변수뿐이다: T 의 블록에서 번호 k 인 문장들은 T 바로 앞의 한 덩어리이고, 각각 연속이 받지 않는
    이름의 Assign 이며 효과가 없다. T 를 담은 문장도 k 면(임시 변수가 필요한 while) 그 몸통에서 T 앞의 문장은 모두
    그 덩어리여야 하고 한 단계 위에서 같은 검사를 한다. 리스트를 쥔 함수의 호출 트리는 user code 가 없고(array-open)
    callee 에는 배열을 넘길 수 없으므로 callee 는 모두 순수하다: (2) 와 (3) 은 front end 가 만들지 않는 IR 을 막는
    보호다. 왜 유효한가: S 가 Call 전에 한 것은 읽기와 순수 계산뿐이고 그 결과는 버린다. 읽기는 효과가 없고,
    인터프리터가 나중에 다시 읽는 것은 다른 스레드의 연산이 S 의 시작 바로 앞에 낀 interleaving 이다. S 앞의 문장은
    모두 섹션 안에서 끝났다.
  - **문장 종류별.** Assign / 주석 붙은 Assign / AugAssign(`s += f(i) * v[j]`: s 를 읽고 부르고 v[j] 를 읽고 저장):
    받음. StoreIndex(`out[i] = f(x) * v[j]`: 값, 그 다음 색인, 저장은 마지막): 받음. `a[i] += f(x)`: CPython 은 색인을
    계산하고 `a[i]` 를 읽은 뒤 부르고 저장은 마지막이다. 색인이 이름이나 상수가 아니면 임시 변수 Assign 이 T 앞에 온다:
    받음(시험 `test_augmented_subscript_with_a_temporary_index_is_accepted`). Return, 식 문장: 받음. `if` 의 시험: 지점은
    그 If 문장(elif 는 안쪽 If). `while` 의 시험(어느 바퀴든): 지점은 그 while 문장, 연속은 루프 연속과 같다. `for` 의
    `range` 경계: 지점은 그 for 문장, 단순 사본. `and` / `or` / 조건식 / 비교 사슬의 피연산자: 문장 전체를 다시 실행.
    한 문장의 두 Call(`f(a) + f(b)`): 뒤의 것이 deopt 하면 앞의 순수 결과를 버리고 다시 계산(관측되지 않음). 거절:
    루프 else·try·with·match 안의 문장(front end 가 받지 않는다), 병렬 루프가 있는 함수, 그리고 (2)·(3) 을 어기는 IR.
  - **snapshot 은 있으나 리스트 copy 가 없는 함수**(entry global 만, 버퍼만): 앞과 같이 그 자리에서 redo 한다. 같은
    결함(copy 를 덮어씀)은 없다: 버퍼는 copy 가 없고 저장이 바로 메모리에 간다. 관찰(고치지 않음): GIL 빌드에서 entry
    global 을 가진 impure 함수의 redo 는 해석 callee 가 GIL 을 넘기는 지점이 되어, 아 의 경우 2 와 같은 꼴(다른 스레드의
    `G = 2; o.x = 2` 뒤에 옛 G 와 새 o.x)을 GIL 빌드에서도 만들 수 있다. free-threaded 빌드에서는 redo 와 무관하게 아 의
    결함이다. #414 에 속한다.
  - **결과.** 다섯 벤치마크의 컴파일 함수 집합은 develop 과 같다. 생성 C 가 바뀐 것은 spectral_norm 뿐이다: `mul_av`·
    `mul_atv` 의 impl 과 fast twin 에서 Call 의 redo 가 문장 출구가 되었고, 연속 두 개(`__tp_resume_mul_av_s3`,
    `__tp_resume_mul_atv_s3`)가 모듈 소스에 붙었다(`clang -fsyntax-only` 통과). 루프 연속과 poll 의 C 는 그대로다.
  - **시험(`test_stmt_exit.py`).** resume 의 문장 지점 차분 시험(계측한 사본이 S 의 n 번째 시작에서 `locals()` 와 루프
    상태를 들고 예외를 던지고, 그 상태로 부른 연속이 끝까지 돈 원래 실행과 결과·예외·리스트가 같아야 한다; 현재 바퀴의
    나머지를 뺀 변형 연속은 잡혀야 한다), front end 의 번호, verifier 의 거절과 수락, 생성 C 의 구조(창 안에 `tp_cg_redo`
    가 없음, write-back 이 `tp_cs_end` 앞), 그리고 컴파일한 확장의 동작(CI): callee 가 첫·중간·마지막 바퀴, 중첩 루프,
    if 시험, while 시험, return 에서 넘칠 때 인터프리터와 같은 결과·리스트; 해석 callee 가 도는 순간 리스트가
    인터프리터의 값을 가짐(callee 의 해석 실행이 같은 스레드에서, 또는 다른 스레드를 띄우고 join 해서 `v[5]` 를 쓴다:
    창 안 redo 는 copy 의 낡은 값을 읽어 빨강); 연속 안의 traceback 이 원래 함수 이름과 줄; 변형(`cgen._redo_inside_window`
    를 켠 빌드)이 잡힘. 컴파일이 필요한 시험은 이 글을 쓴 에이전트가 돌리지 않았다(AGENTS.md 10).
  - 앞에서 #390 의 5 를 거절하지 않은 이유였던 `test_class_methods.py` 의 EXPECTED 는 바뀌지 않는다.
- 6 은 고치지 않았다(드묾, 고치려면 원소마다 참조를 하나 더 쥐어야 한다).
- 관련 관찰(이 이슈 밖): entry global 을 입구에서 한 번 읽는 것은 다른 스레드가 그 전역을 바꾸는 경우, 함수가
  나중에 다른 공유 상태(다른 entry global 의 Call 지점 읽기, 객체 필드)를 읽으면 interleaving 과 안 맞을 수 있다.
  리스트 섹션 안에서는 위 검증으로 막힌다.

#### 사. 잠그지 않는 원소 읽기가 보는 저장 순서 (#391)

**출처.** 이슈 #391 본문 ("Done when: API.md and SPEC N-8 state exactly which operations see the call as atomic,
with that argument"). 지킨 제약: GIL 전용 기능 없음, Python 동작 변화 없음, 공개 critical section API 만(리더,
2026-11-13). 아래 판정의 근거는 CPython `v3.15.0rc1` 소스를 읽은 것이고, 수정 방식은 **에이전트 제안, 확인되지
않음**이다. 시험은 이 글을 쓴 에이전트가 돌리지 않았다(AGENTS.md 10, CI 가 결과를 남긴다).

**판정: CPython 이 만들 수 없는 결과가 있었다(읽어서 확인, 실행으로는 아직 보지 못함).**
- 쓰기는 release store 다: `PyList_SetItem`(`Objects/listobject.c:473`), 인터프리터의 `STORE_SUBSCR_LIST_INT`
  (`Python/bytecodes.c:1444`). 잠그지 않는 원소 읽기는 seq_cst load 다: `a[i]` 는 `_PyList_GetItemRef`
  (`bytecodes.c:1149`) → `list_get_item_ref`(`listobject.c:353-378`) → `_Py_TryXGetRef`
  (`Include/internal/pycore_object.h:610`). 반복(`listiter_next`, `listobject.c:4074`)도 같으므로 `for x in a`,
  `sum(a)`(`Python/bltinmodule.c:2884` 의 `PyObject_GetIter`), `in`(`list_contains`)도 잠그지 않는다. 그래서 다른
  스레드가 인터프리터의 저장 하나를 보면 그 스레드의 앞선 저장도 모두 본다(release/acquire 의 메시지 전달).
- 리스트를 잠그는 연산은 호출 전체를 한 단계로 본다: `list(a)`·`extend`(`_list_extend`, `listobject.c:1468`),
  슬라이스(`list_slice_wrap`, 3652-3667), 비교(`list_richcompare`, 3501-3507), `a + b`(`_PyList_Concat`, 802-816),
  저장, 다른 compiled 함수의 copy-in. 이것은 유효하다: 인터프리터의 저장 사이에 다른 스레드의 잠금 연산이 하나도
  끼지 않은 실행과 같다. (단, 창 안에서 기다리는 지점이 없을 때다. 그 결함은 #390, 위 바(#413) 에서 다룬다.)
- 잠그지 않는 읽기에는 반례가 있었다. develop(9376f96a)의 write-back 은 끝에서 dirty 칸을 **색인 순서로** 저장한다.
  `a[1] = x; a[0] = y` 를 컴파일하면 write-back 은 a[0] 을 먼저 쓰고, 그 사이에 `a[0]` 다음 `a[1]` 을 읽는 스레드는
  새 a[0] 과 옛 a[1] 을 볼 수 있다. 인터프리터에서 a[0] 의 저장은 a[1] 의 저장 뒤이므로 새 a[0] 을 본 읽기 뒤의
  a[1] 읽기는 새 값을 본다. 이 결과는 어떤 interleaving 에도 없다.
- 저장 순서를 바꿔서는 고칠 수 없다. 같은 칸을 다른 칸 사이에 두 번 쓰면(`a[0] = 1; a[1] = 1; a[0] = 2`, 루프에서
  흔하다) 최종값 (2, 1) 만 쓰는 write-back 은 a[0] 을 먼저 쓰면 (2, 0) 을, a[1] 을 먼저 쓰면 (0, 1) 을 보인다.
  인터프리터는 둘 다 지나지 않는다.
- rc1 에서 실제로 보이는 범위: 새 원소의 잠금 없는 incref 가 성공해야 한다. write-back 이 만든 새 float 나 큰 int 는
  공유 refcount 가 0 이라 `_Py_TryIncRefShared` 가 실패하고(`pycore_object.h:548-555`), 읽기는 리스트 섹션으로
  떨어져(`list_item_impl`, `listobject.c:335-351`) 호출이 끝나기를 기다린다. 그래서 rc1 에서 반례가 보이는 것은
  immortal small int(-5..256)를 저장한 `list[int]` 다. 이것은 refcount 구현의 세부라 수정은 여기에 기대지 않는다.

**수정 (에이전트 제안, 확인되지 않음): free-threaded 빌드에서 저장을 그때그때 리스트에 쓴다(write-through).**
- `StoreIndex` 는 `tp_*_array_st` 가 된다: copy 의 칸을 쓰고, `TP_LIST_WRITE_THROUGH`(free-threaded 빌드에서 1)이면
  같은 값을 `PyList_SetItem` 으로 바로 리스트에 쓴다. wrapper 가 쥔 섹션 안이므로 `PyList_SetItem` 의 섹션은 건너뛴다
  (`Python/critical_section.c:29-45`, 맨 위 섹션이 같은 mutex). 다른 스레드는 섹션이 있는 동안 리스트에 쓸 수 없으므로
  copy 는 계속 읽기의 근거로 맞다.
- 왜 유효한가: 저장의 순서와 값이 인터프리터의 것과 같고 각각 release store 다. 잠그지 않는 읽기는 인터프리터의
  저장이 하나씩 지나가는 상태를 본다. 잠그는 연산은 여전히 호출 전체(또는 poll 사이)를 한 단계로 본다. 값을 만들다
  실패하면(MemoryError) 그 칸은 옛 값으로 남고 오류로 끝난다: 인터프리터도 값을 만들 때 실패하고 저장하지 않는다.
  예외로 끝나는 호출에서 그때까지의 저장이 보이는 것은 develop 의 write-back 과 같다.
- 병렬 영역(SPEC N-15): 작업 스레드는 Python 객체를 만지지 않으므로 칸을 dirty 로만 표시하고, 호출 스레드가 join 뒤에
  반복 순서대로, 몸통의 저장 순서대로 `tp_*_array_flush1` 로 쓴다(연속한 같은 리스트 저장은 하나로 본다: 앞의 값을
  놓친 읽기는 인터프리터에서도 가능하다). 다른 리스트 저장 사이에 같은 리스트를 다시 쓰는 몸통(a, b, a)은 최종값으로
  보일 수 없는 상태가 있어 free-threaded 에서는 영역을 쓰지 않고 순차 루프로 돈다. 지금의 경계 증명으로는 몸통이
  리스트 매개변수 하나에만 저장하므로(루프 자신의 리스트만 증명된다) 이 경우는 생기지 않는다.
- GIL 빌드: 호출 중에 다른 스레드가 돌지 않고 poll 은 먼저 write-back 하므로, 저장은 dirty 표시만 하고 끝에서
  write-back 한다(#391 전과 같다). 결과가 다른 기능이 아니라 같은 결과를 내는 두 구현이다.
- 비용(측정 전): 저장마다 객체 하나와 `PyList_SetItem` 하나. 칸마다 한 번 쓰는 루프(spectral_norm `mul_av`·
  `mul_atv`)는 write-back 과 같은 수이고, 같은 칸을 여러 번 쓰는 루프는 그만큼 더 든다. 다섯 벤치마크의 컴파일 함수
  집합은 같다(front end + verifier + cost 를 develop 과 이 변경에서 돌려 비교). 생성 C 가 달라진 것은 spectral_norm 의
  저장 세 곳뿐이다.
- 남은 점(고치지 않음): (1) 위 바 의 6(write-back 의 `PyList_SetItem` 이 다른 스레드 소유 원소를 decref 하며 bucket
  mutex 에서 detach)은 write-through 에서도 같은 횟수로 생기지만 호출 중간에 생긴다. 그 사이 다른 스레드가 쓰면
  copy 가 낡는다. 바 의 5(redo Call)는 문장 출구로 고쳤다. (2) `array.array` 버퍼는 rc1 의 CPython 자체가 잠금도 atomic 도 없이
  읽고 쓴다(`Modules/arraymodule.c:664-681`). CPython 이 순서를 보장하지 않으므로 이 논증 밖이다.
- 시험(`test_free_threaded.py`): `fill_down_int`(높은 색인부터 저장)를 부르는 스레드와 `xs[0]` 다음 `xs[-1]` 을 읽는
  스레드 셋, 늘 `xs[-1] >= xs[0]`(develop 에서 빨강 예상, 경합이라 우연히 통과할 수 있다); 리스트 저장이 모두
  `tp_*_array_st` 를 거치는지(develop 에서 빨강, 생성 C 로 확인함); 변형 시험(`race_mutant`, CI 밖): 런타임의
  `TP_LIST_WRITE_THROUGH` 를 끈 빌드가 잡혀야 한다.

#### 아. 입구에서 한 번 읽는 entry global (#414)

**출처.** 이슈 #414 본문 ("Done when: either an argument that every such outcome is a valid interleaving, or a test
that shows the disagreement and a fix"). 판정과 제안은 **에이전트 제안, 확인되지 않음**이다. 아래 "구현" 이
#413 의 장치 위에 올린 수정이다(코디네이터의 설계를 구현, 에이전트 제안, 확인되지 않음).

**판정: 유효하지 않은 실행이 있다(읽어서 확인, 재현하지 않음).** 근거: `G = 2`(STORE_GLOBAL) 는 dict watcher 를
먼저 부르고(`Objects/dictobject.c:2009`) 값을 release store 한다(`STORE_VALUE`, 322, 2017). 인터프리터의
`LOAD_GLOBAL` 은 consume load(`bytecodes.c:2360`), `PyDict_GetItemRef` 는 잠그지 않는 조회다. 객체 슬롯 저장은
release store(`Python/structmember.c:326`). 그래서 인터프리터에서 다른 스레드 B 의 나중 쓰기를 본 읽기 뒤의 전역
읽기는 B 의 앞선 재바인딩을 본다. 컴파일된 함수 f 는 entry global 을 입구에서 한 번 읽는다(wrapper, 또는 Call
지점의 callee 입구). 경우(처음 값은 모두 1, B 는 프로그램 순서로 두 줄을 쓴다):
1. **callee 의 entry global.** B: `G = 2; H = 2`. f(entry G): `return g() * 10 + G`, g(entry H, 순수, redo Call):
   `return H`. 인터프리터: g 의 H 읽기 다음 f 의 G 읽기 → 11, 12, 22. 컴파일: G 는 입구(1), H 는 Call 지점(2) → 21.
   유효하지 않다.
2. **객체 필드.** B: `G = 2; o.x = 2`. f(o: C, entry G): `return o.x * 10 + G` → 같은 꼴로 21. 유효하지 않다.
3. **entry global 둘.** 입구는 `entry_globals` 순서로 G 다음 H 를 읽는다. B: `G = 2; H = 2`. f: `return H * 10 + G`
   (프로그램은 H 를 먼저 읽는다). 컴파일은 (G = 1, H = 2) 를 읽을 수 있고 21 을 낸다. 인터프리터는 H = 2 를 보면 G = 2
   를 본다. 유효하지 않다. 다른 공유 읽기가 없고 프로그램이 입구와 같은 순서로 한 번씩만 읽으면 유효하다.
4. **유효한 경우.** entry global 하나에 입구 뒤의 다른 공유 읽기가 없으면, 모든 읽기를 입구 시각에 둔 실행과 같다
   (wordfreq `next_state` 의 `MOD`). 리스트 매개변수의 원소는 섹션 안에서 바뀌지 않고 develop 의 wrapper 는 entry
   global 을 copy-in 뒤, 섹션 안에서 읽으므로 둘은 한 순간의 값이다(#413 은 이 읽기를 섹션 앞으로 옮기고 epoch 로
   검증한다). 3 리스트 이상의 순수 함수는 entry global 을 가질 수 없다(`verify/array-direct`). `array.array` 버퍼는
   위 사 (2) 처럼 CPython 이 순서를 보장하지 않는다.
5. 같은 꼴로 보이나 확인하지 않은 것: 클래스 이름 전역(module docstring 의 규칙 8: impure 함수는 입구에서 한 번
   확인한다)을 `New`·`IsExact` 가 쓰는 경우.

**제안 (에이전트 제안, 확인되지 않음, 구현하지 않음).**
- **순수 함수:** entry global 의 이름을 `tp_watch_names` 에 넣고(#413 이 리스트를 쥔 함수에 대해 이미 한다), 입구의
  읽기 **전에** `tp_globals_epoch` 를 E0 로 읽고, ok 로 돌아가기 전에 epoch 가 E0 그대로인지 본다. 바뀌었으면
  deopt(아직 아무 효과가 없으니 해석 실행으로 다시 하는 것이 그대로 한 실행이다). 근거: epoch 는 늘기만 하고,
  watcher 는 저장 전에 올린다. B 의 재바인딩 뒤의 쓰기를 본 읽기가 있으면 그 뒤의 epoch 읽기는 바뀐 값을 본다.
  그대로면 [E0, 끝] 동안 감시하는 전역이 하나도 바뀌지 않았으므로 인터프리터의 모든 전역 읽기를 프로그램 위치에
  둘 수 있다. 호출당 atomic load 하나. watcher id 가 없는 모듈은 늘 deopt(#413 과 같다). 값 비교로는 안 된다:
  B 가 `G = 2; x = 2; y = 7; G = 1` 이고 f 가 x 를 읽고, G 를 쓰고, y 를 읽으면, 컴파일은 (x = 2, G = 1, y = 0) 을 내고
  끝에서 다시 읽은 G 도 1 이다. 인터프리터는 x = 2 를 본 뒤 G = 1 을 보려면 B 의 마지막 줄을 본 것이므로 y = 7 을 본다.
- **impure 함수:** 효과 뒤에는 deopt 할 수 없다(사 이후 리스트 저장은 바로 보이고, 버퍼 저장도 그렇다). 후보:
  (가) 입구 뒤의 공유 읽기(entry global 이 있는 callee, FieldGet, 또는 그런 것을 하는 callee)가 있거나 entry global 이
  둘 이상인 impure 함수를 해석 실행으로 둔다(verifier 규칙). 다섯 벤치마크에는 해당 함수가 없다(entry global 이 있는
  컴파일 함수는 `next_state` 하나, 순수). (나) 첫 효과 전에 epoch 를 확인하고 첫 효과 뒤의 공유 읽기를 금지. (다) 임의
  지점의 OSR 출구(위 다 의 (c), (d2) 와 같은 한계). **오너 결정 사항.**
- **#413 과의 관계:** #413(브랜치 feat/tp-390-section-window, 머지 전)은 리스트를 쥔 함수에 `tp_eg_snapshot`
  (모듈 dict 섹션 안의 epoch + 값)과 `tp_eg_current`(copy-in 뒤 epoch 확인), 이름의 `tp_watch_names` 등록을 넣는다.
  위 순수 함수 수정은 같은 E0 를 쓰고 확인 지점을 호출 끝까지 늘리는 것이다. 지금 따로 구현하면 그 장치를 겹쳐 만들고
  충돌하므로, #413 이 머지된 뒤에 그 위에 올리는 것을 제안한다.

**구현 (#414, 에이전트 제안, 확인되지 않음; 코디네이터의 설계 A, B, C 를 이 위에 구현).** 지킨 제약: GIL 전용 기능
없음, Python 동작 변화 없음(모든 실행이 CPython 이 만들 수 있는 interleaving), 공개 API 만.
- **"입구 뒤의 공유 읽기" (cgen `_shared_reads`, verify `_Checker.shared`).** 다른 스레드가 바꿀 수 있는 상태를
  프로그램 위치에서 읽는 노드: OBJ `Global`, `IsExact`·`New` 의 클래스 전역, `CheckMethod` 의 클래스 dict, `FieldGet`
  의 슬롯, 원소 단위로 읽는 리스트(`ir.direct_lists`)의 `Index`·`Len`, 호출자가 쥐지 않은 callee entry global(Call
  에서 읽음). 세지 않는 것: 리스트 copy(섹션이 얼린다), `array.array`·numpy 버퍼 원소(위 사 (2): CPython 자체가 순서를
  주지 않는다), 실패하면 해석 경로를 고를 뿐인 guard(`Param.cls`, `CheckExact`).
- **A. 순수 함수 (`cgen._needs_epoch`).** 리스트 copy 가 없고, 호출 트리가 entry global 이름을 둘 이상 읽거나, 하나와
  다른 공유 읽기를 하는 순수 함수. wrapper 가 watcher id 가 없으면 deopt, 있으면 자기 entry global 과 epoch E0 를 모듈
  dict 섹션 안에서 읽고(`tp_eg_snapshot`, 모듈 dict 만, 이름이 없으면 deopt; 자기 entry global 이 없어도 n = 0 으로
  섹션 안에서 epoch 만 읽는다), OSR 출구는 끄고(호출 안의 poll 은 아래 D 처럼 epoch 를 비교해 deopt 한다), impl 이
  돌아오면 결과(ok)이든 예외(-1)이든 `tp_eg_unchanged(E0)`(acquire fence 뒤 epoch 비교)가 참일 때만 그대로 낸다.
  거짓이면 결과를 버리고(OBJ 는 놓고) 예외는 지우고 deopt 한다(poll 이 낸 예외는 지우지 않는다, D).
  (처음 구현은 호출 동안 snapshot depth 를 올려 poll 이 사용자 코드를 돌리지 않게 했다. 리더 결정 2026-11-15 로
  바뀌었다: D.) 트리 안의 모든 entry global 이름은
  `tp_watch_names` 에 들어간다. 순수 호출자 안의 callee entry global 은 모듈 dict 에서만 읽는다(`tp_eg_read`; 없으면
  callee 의 deopt). 이름 하나에 다른 공유 읽기가 없으면(경우 4, wordfreq `next_state`) 아무것도 바꾸지 않는다(그런
  함수가 A 의 트리 안에 있으면 그 함수도 A 다: D 의 2).
  - **확인은 어느 프레임에서 하는가.** 트리에 밖에서 들어오는 프레임 하나: wrapper(그 아래 impl 과 fast twin, C to C
    callee 는 모두 그 구간 안), 그리고 자기 entry global 이 없는 impure 호출자의 그 Call 지점(같은 snapshot, 같은
    확인, D 의 같은 트리 epoch 내놓기; 바뀌었으면 tp_s = 1 로 callee 를 해석 redo). impl 안의 끝 확인은 없다(poll 의
    비교는 D). 순수 호출자 안의
    callee 는 루트의 구간이 덮는다. entry global 을 쥔 impure 호출자(아래 B)는 callee 의 이름을 모두 쥐어 넘겨야 하고
    다른 공유 읽기가 없어야 하므로 그 Call 에는 확인이 필요 없다(있으면 오히려 틀린다: 해석 redo 가 새 값을 읽고
    호출자는 옛 값을 계속 쓴다).
  - **논증.** (1) watcher 는 저장마다 dict 의 잠금 안에서 저장 **전에** epoch 를 올린다(`Objects/dictobject.c:2009`,
    `tp_class_global_ok` 의 근거와 같다). E0 를 같은 잠금 안에서 읽으므로 E0 때 epoch 만 올리고 저장은 아직인 저장은
    없다. 그래서 E0 를 잠그지 않고 읽으면 틀린다: B 의 watcher 가 E0 전에 올리고 저장이 f 의 읽기 뒤에 오면, f 는 옛 G 와
    B 의 나중 쓰기를 같이 보고 epoch 는 그대로다. (2) 끝의 `tp_eg_unchanged` 가 E0 를 보면 [E0, 끝] 동안 감시하는 전역의
    저장이 시작되지 않았다: f 의 어떤 읽기가 B 의 나중 쓰기를 보았다면(release store 를 읽었다면) 그 앞의 watcher 의
    올림은 acquire fence 뒤의 epoch 읽기에 보인다. 그러면 감시하는 전역은 구간 내내 snapshot 의 값이므로, 인터프리터가
    전역을 프로그램 위치에서 읽어도 같은 값이고, 다른 공유 읽기(필드, d1 리스트 원소, callee 전역)는 각자 실제 시각에
    프로그램 순서로 일어났다. 각 읽기를 실제 시각에 둔 interleaving 이 그 실행이다. (3) callee entry global 을 Call 에서
    잠그지 않고 읽어도 된다: 잠긴 E0 뒤의 저장은 모두 E0 뒤에 올린다. builtins dict 는 이 이름에 대해 감시하지 않으므로
    모듈 dict 만 읽는다. (4) 예외도 결과다: 섞인 상태가 ZeroDivisionError 를 낼 수 있고(시험 `err2`: 옛 G 와 새 o.x
    로 0 으로 나눔, 어떤 interleaving 도 내지 않는다) 그래서 오류 경로도 확인한다. 바뀌었으면 예외를 지우고 redo 하는
    것이 합법인 이유: 순수 함수라 효과가 없고, 지우는 예외는 이 호출의 계산에서 나온 것뿐이다. poll 이 돌린 사용자
    코드(시그널 처리기, pending call)가 낸 예외는 `poll_raised` 로 표시되어 지우지 않는다(D). 그래서 버린 실행은
    관측되지 않고, 해석 redo 가 그대로 한 실행이다. 놓은 객체의 `__del__` 이 낸 예외는 unraisable 이라 전해지지 않는다. (5) 값 비교로는 안 된다: B 가 `G = 2; x = 2;
    y = 7; G = 1` 이면 끝에서 다시 읽은 G 는 1 이지만, x = 2 를 본 실행이 y = 7 을 놓친 것을 알 수 없다. epoch 은 두 번
    올라 E0 와 다르다. (6) watcher id 가 없는 모듈은 늘 해석 실행이다(느릴 뿐 같은 결과).
  - **비용.** 해당 함수마다 호출당 모듈 dict 섹션 한 번(경합하면 기다린다: 여러 스레드가 같은 함수를 부르면 섞일 수
    있다), acquire fence 와 atomic load 하나, thread-local 저장 넷(D). poll 은 그대로 돌고 느린 경로(TP_POLL_INTERVAL
    마다)에 epoch 비교 하나가 더 든다. 감시하는 이름이 자주 바뀌면 redo 가 잦다. 다섯 벤치마크에는 해당 함수가 없다.
- **B. 효과가 있는 함수.** 첫 효과 뒤에는 deopt 할 수 없다.
  - (1) 리스트 셋 이상에 효과(`ir.direct_writer`): entry global 이 없다(`verify/array-direct`), 스칼라 전역은 쓸 때
    읽고(`Unbox(Global)`, 9c847a10) 문장 출구로 나간다, callee 트리에 entry global 이 없다(`_writer_callee_problem`).
    고칠 것 없음. 시험: `test_direct_write.py` 의 `test_writers_lower_without_copy_in_or_entry_globals`,
    `test_a_scalar_global_is_read_at_its_use`, `test_a_callee_with_an_entry_global_is_refused`.
  - (2) 리스트 하나, 둘(창): entry global 은 copy-in 뒤 epoch 로 검증한 한 순간의 값이고(#390), 창 안에서 바뀔 수
    있는 공유 읽기는 위 목록 중 하나도 닿을 수 없다: OBJ `Global`, `IsExact`, `CheckMethod`, 쥐지 않은 callee entry
    global 은 `verify/array-wait`, `FieldGet`·`New` 는 `verify/array-open`, 원소 단위 리스트는 callee 가 배열을 받지
    못하므로 없다. 쥔 callee entry global 은 같은 snapshot 에서 넘긴다. poll 은 창을 끝내고 다시 snapshot 과 epoch
    확인을 하므로 창마다 한 순간이다. 그래서 창 안의 모든 읽기를 그 창의 copy-in 순간에 둘 수 있다. 이것을 지키는
    verifier 규칙: `verify/entry-global-order`(entry global 이 있고 리스트를 쥐거나 순수하지 않은 함수의 호출 트리에
    공유 읽기가 있으면 거절; cgen `_check_entry_order` 도 CGenError). 지금은 array-wait / array-open 과 겹치지만, 그것이
    풀려도 이 구멍이 조용히 열리지 않는다.
  - (3) 리스트 매개변수 없이 효과와 entry global: closed 함수의 효과는 배열 매개변수에 대한 저장뿐이므로(배열은 Call
    로 넘길 수 없다) 이것은 버퍼만 쥔 함수다. 문장 출구는 리스트를 쥔 함수와 direct writer 에만 있어 "쓸 때 읽기" 로
    바꾸려면 버퍼 함수에 연속과 출구를 새로 만들어야 한다: 작지 않다. 그래서 거절한다(`verify/entry-global-order`,
    해석 실행으로 남음): entry global 이 둘 이상이면 한 snapshot 에서 읽고(입구와 poll 모두 `tp_eg_snapshot`, 한 순간),
    호출 트리에 공유 읽기(쥐지 않은 callee entry global 포함)가 있으면 거절. 다섯 벤치마크의 해당 함수: 없음.
  - GIL 빌드: 같은 코드, 같은 논증이다. 다른 스레드가 끼는 곳은 Python 코드가 돌거나 poll 이 GIL 을 넘기는 곳뿐이다.
    A 의 호출 안의 poll 은 GIL 을 넘길 수 있으므로 거기서 다른 스레드가 낄 수 있고, 그 poll 의 epoch 비교와 끝의 확인이
    free-threaded 와 같은 방식으로 다룬다(D). B (2) 는 창 안에 사용자 코드도 redo 도 없고 poll 이 창을
    나눈다. B (3) 와 경우 4 의 함수는 snapshot holder 라 자기 poll(값을 다시 읽어 바뀌면 OSR 출구)에서만 넘긴다.
- **C. 클래스 이름 전역(경우 5) 판정: 같은 결함이 아니다(읽어서 확인).** `New` 와 `IsExact` 는 클래스 전역을 쓸 때
  읽는다: `tp_class_global_ok` 의 캐시된 1 은 epoch 가 그 뒤로 움직이지 않은 동안만 쓰이고, 캐시는 dict 섹션 안에서
  epoch 와 함께 채워지므로 그 시각의 dict 읽기와 같다. 입구로 당겨 읽지 않으므로 그 자체로는 #414 가 아니다. entry
  global 과 함께 있으면 위의 "다른 공유 읽기" 이고 같은 장치로 다룬다(A 는 epoch, B 는 거절). 덧붙여: 규칙 8(효과가
  있는 entry-global 함수는 입구에서 클래스를 확인하므로 안에서 slow path 가 돌지 않는다)의 전제는 free-threaded 에서
  성립하지 않는다(다른 스레드가 확인 뒤에 클래스를 바꿀 수 있다). 지금은 `FieldGet`·`New`·`IsExact` 가 그런 함수에
  있을 수 없으므로(위 B 규칙, 그리고 배열을 쥔 함수의 array-open) slow path 에 닿지 않는다.
- **결과.** 다섯 벤치마크의 컴파일 함수 집합과 생성 C 는 바이트 단위로 같다(`.cache/boost/ft-sets/sets.py` 로
  9c847a10 과 비교). 시험 파일의 소스 문자열 355 개(front end + verifier + cgen)도 컴파일 집합과 생성 C 가 같다:
  기존 front end 출력에는 A 나 B (3) 에 걸리는 함수가 없다.
- **시험.** `test_entry_epoch.py`: 생성 C 구조(wrapper 의 snapshot, 끝의 두 확인, snapshot depth(D 이후: 없음), 한
  순간의 두 entry global, impure 호출자의 Call 지점, 모듈 dict 만 읽는 callee 전역, 감시 이름, 경우 4 는 그대로, 변형 지점)와,
  `-DTP_TEST_EG_HOOK` 로 만든 결정적 동작 시험(CI): wrapper 의 입구 읽기 뒤, 본문 앞에서 hook 이 B 의 두 쓰기를 하고,
  결과는 interleaving 이 허락하는 집합 안이어야 한다(경우 1, 2, impure 호출자, 예외 경로; 경우 3 은 두 읽기가 한
  섹션 안이라 사이에 hook 을 넣을 수 없어 구조 시험과 집합 시험만). 변형(`cgen._epoch_check` 를 끈 빌드)은 정확히
  21.0, 21.0, 21.0, ZeroDivisionError 를 내야 한다. `test_verify.py`: `verify/entry-global-order` 의 거절과 수락.
  컴파일이 필요한 시험은 이 글을 쓴 에이전트가 돌리지 않았다(AGENTS.md 10).
- **남은 점 (고치지 않음).** 리스트 하나, 둘의 순수 함수(창)는 A 에서 빠진다: 창 규칙으로 공유 읽기가 없기 때문이다.
  A 의 함수에 OSR 출구가 없는 것은 D 이후 liveness 비용이 아니다: poll 은 돌고, 바뀌면 deopt 가 호출 전체를 다시 한다.
- **D. 호출 안의 poll (리더 결정 2026-11-15: "시그널(Ctrl-C)과 stop-the-world 요청을 호출이 돌아올 때까지 미루는 것은
  Python 의 동작을 바꾸므로 받아들이지 않는다", 대안으로 epoch 를 poll 마다 확인한다. 아래 수단은 에이전트 제안, 오너
  확인 안 됨).** 지킨 제약(오너): GIL 전용 기능 없음, 관측되는 Python 동작 변화 없음(종료, 예외, 처리기가 돌 수 있는
  지점: 인터프리터가 돌릴 수 있는 지점이면 된다), 공개 C API 만, 새 잠금 없음.
  1. **snapshot depth 를 올리지 않는다.** wrapper 와 impure 호출자의 Call 지점에서 뺐다. 트리 안의 poll
     (`tp_epoch_poll_slow`)이 breaker 를 부르므로 시그널 처리기, pending call, stop-the-world 가 호출 안에서 돈다.
  2. **A 의 함수는 entry global 때문에 snapshot holder 가 되지 않는다** (`_FnGen.snapshot`). A 의 impl 에 들어오는
     길: 루트의 wrapper, 자기 entry global 이 없는 impure 호출자의 Call(둘 다 들어오는 프레임), 순수 호출자(그 호출자도
     A 이거나 리스트를 쥔 함수), entry global 을 쥔 impure 호출자. 뒤의 두 경우는 들어오는 프레임이 없지만 호출자가
     snapshot holder 라 이 스레드에서 사용자 코드가 돌지 않고(snapshot depth), 호출자가 트리의 모든 이름을 한 순간에
     쥐어 넘기며 다른 공유 읽기가 없다(`verify/entry-global-order`). 그래서 "늘 epoch 확인 아래" 라는 가정은 틀렸고,
     확인이 없는 두 경우는 확인이 필요 없는 경우다. 또 A 의 트리 안에 entry global 을 가진 순수 함수(예: 시험의
     `callee_h`)는 holder 라 poll 이 breaker 를 돌리지 않았다. 그래서 그런 함수도 A 로 둔다(`_init_epoch`: 루트의 트리
     구성원 중 리스트 copy 가 없고 entry global 이 있는 순수 함수). 트리 밖에서 불려도 poll 이 돌므로 epoch 가 필요하다.
     새 루트의 트리는 원래 루트의 트리 안에 있으므로 한 번에 닫힌다. 비용은 그 함수의 직접 호출에만 든다(모듈 dict
     섹션과 끝의 확인; watcher id 가 없거나 이름이 builtins 에만 있으면 해석 실행).
  3. **poll 이 낸 예외는 지우지 않는다.** 들어오는 프레임이 `tp_tls.poll_raised` 를 저장하고 0 으로 두고 impl 을 부른 뒤
     읽고 되돌린다. `tp_epoch_poll_slow` 는 breaker 가 NULL 을 내면 1 로 둔다. 끝의 확인은 이 표시가 있으면 epoch 가
     바뀌었어도 예외를 그대로 낸다(순수 함수이고, 인터프리터가 그 지점에서 같은 예외를 낼 수 있다). 처리기나 finalizer
     가 돌린 다른 컴파일 호출은 자기 들어오는 프레임에서 저장, 되돌리므로 바깥 값을 흐리지 않는다. 트리 epoch 가 0 인
     곳의 poll 은 표시를 건드리지 않는다. 순수 함수에는 예외를 잡는 노드가 없으므로 표시가 선 뒤 다른 예외로 바뀌는 일이
     없다.
  4. **종료.** 들어오는 프레임이 E0 를 `tp_tls.tree_epoch` 로 내놓는다(저장, 설정, 되돌림). poll 은 breaker 를
     `tree_epoch = 0` 으로 부르고(처리기가 돌린 것은 이 호출의 일부가 아니다) 되돌린 뒤, 0 이 아니면 E0 와 비교해 바뀌었으면
     1(deopt)을 낸다. 순수 함수라 deopt 는 늘 가능하다: 해석 redo 가 호출 전체를 다시 하고, 이미 돈 처리기는 다시 돌지
     않는다(호출의 첫 바이트코드 전에 돈 실행과 같다; 순수 호출이 남긴 관측 가능한 것이 없다). 그래서 `while not STOP:`
     처럼 입구에서 한 번 읽은 전역에 걸린 루프도, 같은 스레드의 처리기나 다른 스레드가 다시 묶으면 끝난다. #414 전의
     holder(OSR 출구)와 비교: OSR 출구는 연속 함수로 나머지를 해석 실행한다. A 에서는 연속이 없어도 되고(epoch 이 바뀌면
     앞부분이 섞인 상태일 수 있어 그 자리에서 이어 갈 수 없다), deopt 가 더 단순하다. 그래서 OSR 은 계속 끈다.
     `may_deopt` 와 무관하다: 1 은 트리 epoch 가 내놓인 동안, 곧 들어오는 프레임 아래의 순수 프레임에서만 나오고, 순수
     호출자는 `tp_rc = tp_s` 로 올리고, 들어오는 프레임(wrapper 또는 impure Call 의 redo)이 받는다.
  5. **들어온 프레임이 없는 callee.** 트리의 구성원(`_ModGen.tree_member`)은 모두 순수이고 entry global 이 없으면
     holder 가 아니므로 보통 poll 자리(impl 입구 `tp_epoch_poll`, 루프 `tp_epoch_poll_slow`)에서 비교한다. 그래서 낡은
     snapshot 에서 계산한 인자로 도는 callee 의 루프도 끝난다. impure 함수는 트리 구성원이 아니고 그 poll 은 비교하지
     않는다. 트리 안에서 처리기나 finalizer(순수 트리의 decref 가 부른 `__del__`)가 컴파일 코드를 부르면 그 wrapper 를
     지난다: 루트의 wrapper 는 자기 값을 내놓고 되돌리며, 트리 구성원에 닿는 다른 wrapper(`touches_tree`)는 impl 동안
     `tree_epoch = 0` 으로 둔다. 그래서 impure 호출자는 자기가 받을 수 없는 poll 의 deopt 를 보지 않는다. 트리에 닿지
     않는 wrapper 와 poll 은 바뀌지 않는다. 3.15t 의 GC 는 할당 지점이 아니라 eval breaker 에서 돌므로(이 글을 쓴 에이전트가
     CPython 소스로 다시 확인하지 않았다) GC 의 finalizer 는 poll 의 breaker 안에서 돈다.
  6. **poll 자리.** impl 입구(셈 경로), While 과 청크 range 루프(셈 impl, fast twin, region 변형 모두 `poll()` 을
     지난다). 트리 안에서 닿지 않는 자리: `snap_poll`(OSR, 루트는 OSR 이 꺼졌고 다른 구성원은 snapshot 이 없다),
     ForObj(효과라 순수 함수에 없다), 문장 출구와 OSR 연속(효과가 있거나 리스트를 쥔 함수), 병렬 region 의 일꾼(poll 이
     없고 유한하다). 트리 안의 holder 는 버퍼를 쥔 루트뿐이다(callee 는 배열 매개변수를 받을 수 없다): #149 의 보수적
     규칙대로 breaker 는 돌리지 않고(그 호출 동안 시그널은 돌아올 때까지 미뤄진다, #414 와 무관하게 전부터) 루프에서
     `tp_epoch_moved` 로 비교만 해 끝나게 한다.
  7. **비용.** epoch 비교는 느린 경로(TP_POLL_INTERVAL 마다)에만 있다. 트리 밖의 함수는 생성 C 가 같다: 다섯 벤치마크의
     컴파일 집합과 생성 C 는 `.cache/boost/ft-sets/pr415-414.json` 과 바이트 단위로 같다.
  - **시험.** `test_entry_epoch.py` 의 "(poll)" 구조 시험(로컬에서 빨강 확인)과, C 호출 hook
    (`functools.partial(_thread.interrupt_main, SIGINT)`: 바이트코드 없이 시그널을 걸어 두므로 처리기는 호출 안의 poll
    이나 호출 뒤에서만 돈다)으로 만든 동작 시험(CI): (a) 처리기가 바꾼 필드를 호출의 나머지가 본다, (b) 처리기의
    KeyboardInterrupt 가 전해진다(전역을 먼저 다시 묶어도, impure 호출자를 거쳐도), (c) `STOP` 루프가 끝나고 해석 결과를
    낸다. 변형 지점 `cgen._poll_epoch_check` 를 끄면 (b) 의 다시 묶는 경우가 15.0 을 내고(예외를 잃음) (c) 가 끝나지
    않는다. 이 글을 쓴 에이전트는 컴파일이 필요한 시험을 돌리지 않았다(AGENTS.md 10).

#### 자. 속도와 결정: nbody (#41, 2026-12-13)

**출처.** 리더 결정 (2026-12-13, 리더): #41 의 nbody 기준("CPython 대비 10배 이상, 또는 기록된 결정")을 **기록된
결정**으로 닫는다. 아래 수치는 측정이고, 원인은 생성 C 를 읽어 확인했다.

- **측정** (Mac mini 단독, 시작 부하 0.80, 11쌍 교대,
  `benchmarks/typedpython/results/2026-12-13-irackui-Macmini.local-m41-quiet-window.json`): nbody 는 CPython 대비
  2.66배(2.10~2.69). 같은 실행에서 spectral-norm 45.78배, fannkuch-redux 14.67배.
- **원인: 동작 동일성 (3.15t, 리스트 매개변수 세 개 이상).** `advance`, `energy`, `offset_momentum` 은 컴파일된다. 그러나
  리스트가 7개, 7개, 4개라 (d2) 경로로 내려간다. 생성 C 의 안쪽 루프는 원소를 읽을 때마다 `tp_list_ld_f64`
  (`PyList_GetItemRef`, 참조 수 증감, `PyFloat` 언박싱)를 부르고, 저장할 때마다 `PyFloat` 를 새로 만들어
  `PyList_SetItem`(그 리스트의 critical section)으로 넣는다. 인터프리터가 하는 일을 원소마다 그대로 하므로 어떤 CPython
  interleaving 과도 같지만, 배열로 한 번에 복사해 오는 경로(리스트 하나, 둘)의 속도는 나오지 않는다.
- **공개 API 의 한계.** 세 개 이상의 리스트를 copy-in 부터 write-back 까지 한 단계로 묶으려면 모두를 잠가야 하는데, 공개
  critical section API 는 객체 둘까지만 잠근다(가.2, `Include/critical_section.h`: "This API does not provide a way to
  lock more than two objects at once"). `ob_mutex` 직접 사용은 건전하지 않거나 문서가 금한다(나.). 이 범위 안에서 리스트
  경로를 10배로 올리는 방법은 찾지 못했다.
- **결정.** 3.15t 에서 리스트 세 개 이상을 쓰는 수치 루프는 약 2.7배다. 수치 배열은 `array.array("d")`(버퍼)로 쓴다:
  원소가 제자리의 double 이라 위 단계가 없다. 같은 nbody 를 문장 그대로 두고 컨테이너만 바꾼
  `benchmarks/typedpython/variants/nbody_array.py` 가 벤치마크 표에 nbody 와 나란히 실린다. 참고 측정(2026-12-13, 부하
  1.1, 3회, 조용한 구간 아님): 컴파일된 array 변형 0.116초, CPython 의 리스트 nbody 4.98초(43배), CPython 의 array 변형
  8.39초(72배), 컴파일된 리스트 nbody 1.83초. 출력은 넷 다 같다(이 수치는 프로세스 안에서 `main()` 만 잰 것이다).
- **조용한 구간 측정 (항목 1b, 2026-12-13 18:01~18:08, Mac mini 단독, 시작 부하 0.94, 11쌍 교대, 커밋 678caee1,
  `benchmarks/typedpython/results/2026-12-13-irackui-Macmini.local-m41-quiet-window-run2.json`)**: 컴파일된 array 변형은
  CPython 의 리스트 nbody 대비 **34.19배**(8.77~34.49), CPython 의 array 변형 대비 57.78배(57.28~58.22). 프로세스 시작을
  포함한 전체 실행 시간의 비다. 같은 실행에서 리스트 nbody 는 2.66배로 첫 측정과 같았다.

### 4.4 Kotlin 경계의 직접 호출

이 플랫폼에서만 가능한 이점이다.

현재 Kotlin ↔ Python 호출은 `PyObject` 를 거친다. 실측 비용은 다운콜 데스크톱 약 260 ns,
업콜 데스크톱 약 550 ns, iOS 시뮬레이터 약 1.6 µs / 2.3 µs 다 (`docs/investigations/cost-table.md` 계열 측정).

그런데 **Kotlin 쪽 타입은 스텁 생성기(`PythonStubsTask`)가 이미 안다.** `compiled` 코드가 Kotlin 을
부를 때 양쪽 타입이 컴파일 타임에 확정되면, `PyObject` 마샬링을 건너뛰고 **C ABI 로 직접 호출하는
코드를 생성**할 수 있다. 경계 비용을 컴파일 타임에 지우는 것이고, CPython 을 임베드할 뿐인 모조는
구조상 할 수 없는 일이다.

**선행 조건:** 스텁 생성기가 픽스처 대역이 아닌 실제 `pythonx-map.toml` 을 읽고, 생성된 스텁이
IDE·타입 체커가 찾는 자리(pythonx-compose 배포본)에 설치돼야 한다. 2026-10 현재 미완료.

### 4.x 벡터화된 버퍼 루프 (#226)

`array.array[float]` 버퍼 인자(#149)의 원소 접근은 원소 하나당 relaxed atomic 8바이트 접근이다. 컴파일러는 atomic 접근을
벡터화하지 않으므로 `a[i] = a[i] * k` 형태의 저장 루프가 느렸다(측정: 평범한 접근 대비 2.54배,
`benchmarks/typedpython/results/2026-10-17-buffer-atomic-vs-plain.txt`). 해결은 두 레인 벡터 접근 도우미다.

- **적용 모양**: `for i in range(a, b)` (step 1), 본문이 문장 하나, 증명된(`proven`) `x[i] = f(...)` 로 F64 버퍼에 저장하고,
  `f` 는 같은 `i` 에서 증명된 F64 버퍼 읽기, F64 지역, 상수, `+ - *`, 단항 `-` 만 쓴다. 나눗셈(예외 가능), I64(검사된 오버플로),
  증명되지 않은 읽기는 스칼라 경로를 유지한다. 벡터 루프는 두 원소씩 처리하고 나머지는 기존 스칼라 루프(폴링 청크 안)가 맡는다.
- **도우미**: `tp_buf_ld2_f64` / `tp_buf_st2_f64` (`tp_runtime.h`), `TP_BUF_VEC2` 가 정의된 빌드에서만 존재한다.
  `-DTP_NO_BUF_VEC` 는 도우미를 끄고(스칼라 relaxed atomic 으로 되돌림), `-DTP_BUFFER_PLAIN` 빌드에도 없다.
- **대상별로 원소 접근이 단일 복사 원자적인 이유 (8바이트 미만으로 찢어지지 않음)**:
  - aarch64: Arm ARM (DDI 0487), B2.2.1 "Requirements for single-copy atomicity": a read/write of a 128-bit SIMD&FP register
    that is 64-bit aligned is treated as a pair of single-copy atomic 64-bit accesses. The helper is inline asm (`ldr q` / `str q`
    with precise "Q" memory operands, no clobber), so the compiler sees no non-atomic C access and cannot split, merge or reorder it as a plain one;
    the per-element guarantee comes from the architecture. It needs 8-byte alignment, which `tp_buf_enter` already checks.
    **Check the exact wording against the manual revision**: this environment had no copy of the manual, the summary is from memory.
  - x86-64: SDM Vol. 3A 8.1.1 이 보장하는 것은 64비트 경계에 정렬된 쿼드워드 읽기/쓰기까지다. 128비트 SSE/AVX 접근의
    원소별 원자성은 SDM 이 보장하지 않으므로(벤더 별도 문서에만 있음) **인용할 보장이 없어** 구현하지 않았다. x86-64 는
    스칼라 relaxed atomic 경로를 쓴다.
  - 그 밖의 대상(wasm 등): 스칼라 relaxed atomic.
- **C 메모리 모델**: 벡터 접근은 인라인 어셈블리라 C 컴파일러가 보는 비원자 C 접근이 없다. 보장은 C 표준이 아니라 위 아키텍처
  규칙에 있고, 도우미 한 곳에 모아 두어 대상 판별이 한 줄(`#if`)로 드러난다. N-9 의 의미(찢어진 값 없음)는 유지된다.
- **측정** (`benchmarks/typedpython/results/2026-10-25-buffer-vec-scale.txt`): scale 커널, 인라인 어셈블리 도우미로 로드 약 9 에서 평범한 접근 대비
  atomic 스칼라 1.25배, 새 경로(정밀 메모리 피연산자, 4원소 언롤) 0.94배.
- **조용한 구간 측정과 결정 (#41 항목 4, 2026-12-13)**: Mac mini 단독, 시작 부하 0.80, 11라운드
  (`benchmarks/typedpython/results/2026-12-13-irackui-Macmini.local-m41-quiet-window.json`). 평범한 접근 대비 시간비는
  벡터 경로 1.773, atomic 스칼라 2.510 이고, 벡터는 atomic 스칼라의 0.705 다. 위 10-25 측정(로드 약 9)의 0.94 는 재현되지
  않았다. #274 의 규칙("벡터가 평범한 접근의 10% 이내가 아니거나 atomic 스칼라보다 빠르지 않으면 되돌린다")을 글자대로
  적용하면 되돌림이지만, **벡터 경로를 유지한다 (리더 결정, 2026-12-13)**. 근거: 규칙의 취지는 느린 경로를 되돌리는
  것인데, 되돌리면 남는 것은 atomic 스칼라 경로라 같은 커널이 1.42배 느려진다(2.510 / 1.773). 평범한 접근은 버퍼의
  기본 경로가 아니다(#149 가 원소 접근을 relaxed atomic 으로 정했고 `-DTP_BUFFER_PLAIN` 은 비교용 빌드다). `quiet_window.py` 의 판정도 이 기준(벡터가 atomic 스칼라보다 빠르면 유지)을
  쓴다.

## 5. 등급 2, 별도 언어 없는 커널

> **결정 (2026-10-04, 메인테이너):** GPU 커널과 CPU SIMD 는 탐색이 아니라 **약속**이다 (INTENT §1.5).
> 아래 백엔드 결정의 근거는 [`typedpython-kernel-backend.md`](../investigations/typedpython-kernel-backend.md)
> 와 [`typedpython-kernel-ir.md`](../investigations/typedpython-kernel-ir.md) 에 있다. 두 조사는 실제 기기
> 성능을 재지 않았다. 아래 "측정" 표기가 붙은 항목은 첫 조각에서 확인한다.

### 5.1 하드 제약: AOT

**iOS 는 런타임 코드 생성을 금지한다.** torchnative `docs/design/DESIGN.md` 는 이 이유로 Triton 을
기각했다. Android 에도 인앱 GPU 컴파일러 툴체인이 없고, autotuning 워밍업은 짧은 세션에서 상각되지
않는다. 따라서 **커널은 빌드 타임에 컴파일된다.** JIT 은 데스크톱 개발 편의로만 허용한다. 컴파일러는
빌드 도구에만 들어가고 앱에는 컴파일된 커널만 실린다. 그래서 컴파일러 쪽 의존성의 무게는 앱 크기가
아니라 툴체인의 문제다.

### 5.2 커널 모델: 타일 우선, SIMT 는 폴백

파이썬 함수에 `@kernel` 을 붙인다.

- **기본은 타일 수준이다.** 타일 복사, 타일 행렬곱, 단계별 파이프라이닝, 공유 메모리·레지스터 조각
  할당을 1급 연산으로 둔다 (TileLang 의 `T.copy` · `T.gemm` · `T.Pipelined` 와 같은 층위). AI 커널의
  성능은 행렬 유닛(텐서 코어, Apple simdgroup_matrix · Metal 4 cooperative tensor, Vulkan
  `VK_KHR_cooperative_matrix`)과 메모리 계층을 쓰는 데서 나오고, 그것을 표현하는 단위가 타일이다.
- **SIMT(스레드 인덱스 기반)는 폴백이자 저수준 탈출구다.** 행렬 유닛이 없는 기기가 실제로 많다
  (Mali 대부분, 구형 Adreno). 타일 연산은 행렬 유닛이 없으면 SIMT 코드로 낮춰진다.
- 커널 안: 고정 dtype 스칼라(f32, f16, bf16, int8 포함), 버퍼·텐서 뷰, 산술, 제어 흐름, 배리어.
  객체 생성·힙 할당·예외·파이썬 호출은 없다. 위반은 등급 1 과 같은 게이트에서 컴파일 에러.
- **커널 함수도 유효한 파이썬이다.** 타일 연산은 CPU 참조 구현을 가진 일반 파이썬 함수이고, 커널은
  CPython 에서 그대로 실행되어 수치를 대조할 수 있다. TileLang · Triton · JAX Pallas 와 갈리는 지점이다
  (Pallas 는 CPU 에서 `interpret=True` 로만, JAX 위에서 돈다).
- **참조 구현은 numpy 에 의존하지 않는다 (결정 2026-10-04).** 타일 연산의 CPU 참조는 순수 파이썬(표준
  라이브러리의 `array`, `memoryview`, `struct`)으로 쓴다. 참조의 목적은 정답이지 속도가 아니다. 커널을
  JAX · torch · numpy 없이 CPython 만으로 실행할 수 있다는 것이 Pallas 대비 차별점이고, 첫 조각의
  시험으로 박는다 (§6 의 4).

### 5.3 CPU SIMD: `@compiled` 의 벡터화

Mojo 의 절반은 CPU SIMD 다. 등급 1 `@compiled` 의 C 백엔드(§4.3)가 이 자리를 맡는다.

- 첫 단계는 **C 벡터 확장**(`__attribute__((vector_size))`)으로 NEON · AVX 를 내는 것이다.
- 행렬곱 같은 핫 커널은 손으로 쓴 NEON 경로를 둔다.
- 벡터 폭과 dtype 을 표현하는 타입은 등급 2 의 타일·dtype 표기와 같은 어휘를 쓴다.

이 절은 조사가 얕다(investigations 의 [I] 표기). 첫 GPU 조각 다음에 별도로 설계한다.

### 5.4 IR: 우리 것, MLIR 에 사상되게

프론트엔드(유효한 파이썬 커널을 읽는 부분)와 IR 은 우리가 만든다. "CPython 에서 그대로 실행" 원칙을
지키는 길이 이것뿐이다. 다만 IR 은 **MLIR 의 gpu · vector · linalg 구조에 그대로 사상되게** 설계한다.
나중에 MLIR 로 옮기거나 둘 사이를 오가는 비용을 낮추기 위해서다.

- **MLIR 파이썬 휠은 선택적 보조 도구다.** SPIR-V · PTX 직렬화, 검증, 교차 대조에 쓴다. 공식 휠은
  LLVM 의 nightly(eudsl, alpha)이고 PyPI 에 없으며, 3.14t 휠은 있으나 **3.15t 휠은 아직 없다**(조사
  시점 2026-10-04). 그래서 3.14t 별도 프로세스에서 돌리고, 날짜를 고정한 휠을 잠금 파일에 둔다. 빠지면
  SPIR-V 를 직접 내는 쪽으로 돌아간다.
- MLIR 의 타일링 · 벡터 · transform 패스를 쓸지는 **첫 조각이 동작한 뒤** 정한다.
- 채택하지 않는 것(참고 자료로만): TileLang/TVM (Vulkan 백엔드 없음, 커널이 일반 파이썬으로 실행되지
  않음), CubeCL (진입점이 Rust 매크로, JIT 전용), IREE (모델 단위 입력과 자체 출력 형식, SPIR-V 코드
  생성만 떼어 쓸 공식 경로 없음), xDSL (spirv 방언·SPIR-V/MSL/PTX 출력기 없음).
- IREE 기각은 **커널 컴파일러로서의** 평가다. **모델 통째 배포** 관점에서는 JAX 가 StableHLO 를 내고
  IREE 가 그것을 모바일로 AOT 컴파일하는 길이 경쟁자로 남는다 (§5.10).

### 5.5 출력기: 대상별로 교체 가능

    @kernel (유효한 파이썬) → 프론트엔드 → 우리 IR ─┬─ SPIR-V ──── Vulkan (Android, 데스크톱)
                                                    ├─ MSL 직접 ─ Metal (iOS, macOS)
                                                    ├─ WGSL ───── WebGPU (웹)
                                                    ├─ PTX ────── CUDA (데스크톱)
                                                    └─ C + 벡터 확장 ─ CPU (참조 · 폴백)

- **Apple 은 MSL 을 직접 낸다.** SPIRV-Cross 를 거치면 행렬 유닛이 8x8 float simdgroup 까지만 가고,
  Metal 4 텐서 연산(MSL 4 전용)에는 닿지 않는다.
- **MSL 과 WGSL 출력기는 어느 IR 을 택해도 우리가 쓴다.** MLIR 상류에 두 대상이 없다.
- SPIR-V 와 PTX 는 직접 내거나 MLIR 휠로 직렬화한다 (§5.4).
- **커널 번들은 IR 버전과 출력기 버전을 기록한다.** 런타임은 맞지 않는 번들을 거부한다. `jax.export` 가
  호환 창을 명시하는 것과 같은 자리다.

### 5.6 런타임과 착지점: torchnative

**별도 런타임을 만들지 않는다.** 커널은 torchnative 의 장치 계층에서 실행된다.

- **Vulkan:** torchnative `torch_c/src/vulkan.rs` 는 이미 SPIR-V 를 싣고(`include_bytes!`), 파이프라인을
  만들고, push constant 로 shape 을 넘겨 실행한다. 첫 조각은 glslc 로 만든 셰이더 자리에 우리
  컴파일러가 만든 SPIR-V 를 넣는 일이다.
- **Metal:** candle-metal 경로. 우리 MSL 커널을 거기에 붙이는 방식은 torchnative 와 정한다 (§8).
- **wgpu 는 웹 전용이다.** torchnative 가 기기에서 두 방식을 나란히 재 보았다: ash 는 크레이트 4 개
  719 KB, wgpu 는 60 개 6.77 MB 이고 torchnative 는 ash 를 권고했다(`docs/devices/VULKAN.md` §5.3).
  wgpu 를 네이티브 런타임으로 쓰면 행렬 유닛이 실험 기능 뒤에 갇힌다.
- **착지:** 컴파일된 커널은 `torch.library` 커스텀 op, 또는 torchnative 가 빌드 타임으로 옮긴 HF
  `kernels` 번들 리졸버의 항목으로 등록된다. 그러면 `transformers` 코드가 수정 없이 그 커널을 쓴다.
  `kernels` 규격에 `vulkan` 슬롯이 없는 구멍을 이 커널이 메운다.
- **수치 기준:** torchnative CPU 경로(bf16/fp16 에서 비트 일치하는 `flash.rs` 등)가 정답지다. 커널의
  일반 파이썬 실행, torchnative CPU, GPU 출력의 세 쪽을 대조한다.
- **자동 융합은 뒤로 미룬다.** torchnative 의 그래프 캡처로 `torch.compile` 을 대신하는 길(캡처한
  그래프의 융합 구간을 커널 컴파일러로 넘김)은 가치가 크지만, 그 캡처는 동적 shape · in-place 변경 ·
  제어 흐름을 거부하고 LLM 의 KV 캐시 갱신이 in-place 라 정면으로 걸린다. 그전까지는 리졸버를 통한
  레이어 교체로 착지한다 (§5.9).

### 5.7 빌드 타임 오토튜닝

같은 커널도 타일 크기, 파이프라인 단계 수, 워크그룹 크기에 따라 몇 배씩 차이가 난다. Triton ·
TileLang · MLC-LLM 은 이것을 자동 탐색한다. 모바일에서는 실행 중에 탐색할 수 없으므로(§5.1) 탐색을
**빌드 타임으로 옮긴다.**

- 커널마다 조정 가능한 매개변수(타일 크기, 단계 수, 워크그룹 크기, 행렬 유닛 사용 여부)를 선언한다.
- **GPU 계열별로 실기기에서 탐색한다:** Adreno 세대, Mali, Apple GPU 세대, 데스크톱. 실기기 팜이나
  CI 의 기기 러너가 필요하다.
- 결과는 **설정표로 번들에 실리고**, 런타임은 기기를 식별해 표에서 고른다. 표에 없는 기기는 보수적인
  기본 설정과 SIMT 폴백을 쓴다.
- 탐색 결과는 커널 소스, 컴파일러 버전, 드라이버 계열을 키로 캐시한다. 소스가 바뀌지 않으면 다시
  탐색하지 않는다.

탐색 없이는 첫 커널이 손으로 튜닝한 코드보다 느릴 가능성이 크다. 그래서 오토튜닝은 단계 5(타일
행렬곱)의 일부다.

### 5.8 성능 기준선

이 설계는 성능 상한을 막는 장애물을 치운 것이지, 속도를 보장하지 않는다. 경쟁력은 측정으로만
주장한다.

- **비교 대상:** 같은 기기에서 llama.cpp(Vulkan, Metal 백엔드)와 Apple MLX 의 softmax, matmul,
  attention. 모바일에서 실제 경쟁 상대는 Mojo 가 아니라 이들과 MLC-LLM, ExecuTorch 다. 데스크톱 CUDA
  에서는 Triton · TileLang 이 기준이다.
- **첫 조각부터** 측정 테스트로 박는다(AGENTS.md §14). 기록하는 값은 커널 시간과 기준 대비 비율이고,
  수치 오차는 §5.6 의 세 쪽 대조로 따로 본다.
- **목표(안):** 모바일에서 llama.cpp · MLX 의 손 튜닝 커널에 근접하는 것. 구체적인 비율은 첫 측정 뒤
  메인테이너가 정한다.
- 측정은 AGENTS.md §8 을 따른다: 단독 실행, 부하 확인, 필터 없이.

### 5.9 자동 융합 (torchnative #68)

LLM 디코딩은 작은 연산이 많아 연산 사이의 디스패치와 메모리 왕복이 커널만큼 시간을 먹는다.
`torch.compile` 이득의 대부분이 융합이다. §5.6 이 미룬 그래프 캡처 기반 융합(동적 shape, in-place KV
갱신 문제)은 torchnative #68 에서 다룬다. 그전까지 모델 전체 수준의 속도 경쟁력은 제한된다.

### 5.10 JAX 와의 관계: 어디서 이기고, 무엇을 torch 에 맡기는가

> **결정 (2026-10-04, 메인테이너):** 설계는 JAX 대비 장점이 분명해야 한다. **torch 가 JAX 만큼
> 성능을 내는 부분만 torch 에 맡기고**, 그렇지 않은 부분은 목록으로 두어 따로 판단한다. 근거는
> [`typedpython-vs-jax.md`](../investigations/typedpython-vs-jax.md).

**포지셔닝.** "JAX 보다 낫다" 가 아니라 **"JAX 가 가지 않는 곳에서 이긴다"** 로 쓴다. 근거가 이 범위에서만
선다.

| 우리가 이기는 곳 | 근거 (조사 2026-10-04, 웹 요약 경유) |
|---|---|
| 모바일 GPU(Vulkan, Metal)가 1급 대상 | Pallas 의 GPU 하강은 Mosaic GPU(Hopper 이상)이고 Triton 백엔드는 deprecated, Vulkan/Metal 백엔드 없음. jax-metal 은 macOS 15.6 에서 실패하는 이슈가 열려 있다 |
| 파이썬 의미 보존 | `jit` 은 트레이싱이라 부작용이 트레이스 때만 실행되고, 값 의존 분기는 에러, 배열은 불변, 범위 밖 인덱스는 clamp 된다. Pallas 커널은 JAX 없이 실행되지 않는다 |
| 빌드 타임 타입 게이트 | jaxtyping 은 실행(트레이스) 시점 검사이고 정적 검사기에는 `Array` 로만 보인다. 단, 우리도 shape 오류는 정적으로 잡지 못한다 |
| 생태계 착지 | transformers v5 가 TF 와 Flax 를 제거하고 PyTorch 만 남겼다. torch op 착지(§5.6)가 그 생태계에 붙는다 |

**torch 에 맡기는 조건.** JAX 의 강점 중 우리가 직접 만들지 않는 것은 torch 가 맡는다. 다만 **torch 가
JAX 와 같은 수준의 성능을 낸다는 근거가 있을 때만** 맡긴다고 확정하고, 근거가 없으면 아래 목록에 둔다.
2026-10-04 현재 어느 항목도 측정 근거가 없으므로 **전부 "판단 대기"** 다.

| 기능 | JAX | torch 대응 | 판단 |
|---|---|---|---|
| 전체 프로그램 융합 | XLA | 데스크톱 `torch.compile`(Inductor). 모바일은 불가, torchnative 그래프 캡처로 대체 예정(#68, §5.9) | 판단 대기. **모바일에서는 알려진 격차** |
| 자동 미분 (`grad`) | 함수 변환, `jit` 과 합성 | `torch.autograd`, `torch.func.grad` | 판단 대기 (학습 성능 비교 없음. 온디바이스 목표상 추론이 우선) |
| 벡터화 (`vmap`) | `jit` 안에서 융합까지 | `torch.func.vmap` | 판단 대기 (`vmap` + 컴파일 조합의 성능 비교 없음) |
| 변환의 합성 (`jit`·`grad`·`vmap`) | 1급 | `torch.func` + `torch.compile` | 판단 대기 |
| 샤딩, 다중 기기 | `shard_map`, pjit | DTensor, FSDP | 판단 대기 (온디바이스 목표 밖일 가능성) |
| TPU · Hopper/Blackwell 커널 성숙도 | Mosaic TPU/GPU | torch_xla, Triton | 판단 대기 (데스크톱 CUDA 는 §5.8 의 Triton·TileLang 기준) |
| 내보낸 산출물의 호환 보장 | `jax.export` 후방 6 개월, 전방 3 주 | `torch.export`, ExecuTorch | 판단 대기. 우리 커널 번들은 IR 버전과 출력기 버전을 기록한다(§5.5) |

각 항목은 측정(같은 작업을 JAX 와 torch 로 실행한 시간)이나 메인테이너 판단으로 "torch 에 맡김", "우리가
만든다", "범위 밖" 중 하나로 닫는다 (§8 의 8).

**불분명한 것.**

- **JAX + IREE 모델 배포.** `jax.export` 의 StableHLO 를 IREE 가 AOT 컴파일해 모바일에 싣는 길은 이론상 있다.
  IREE 는 §5.4 에서 *커널 컴파일러로서* 기각했지만(코드 생성만 떼어 쓸 공식 경로 없음), *모델 통째 배포*
  관점에서는 경쟁자다. 실제로 iOS/Android GPU 에서 도는 사례는 찾지 못했다.
- **성능.** 양쪽 모두 모바일 측정이 없다. "JAX 보다 빠르다" 고 주장할 근거는 지금 없다 (§5.8).
- **데스크톱 CUDA(PTX) 와 Mosaic GPU.** 비교 근거가 없다.

### 5.11 선례, Taichi

파이썬 문법으로 Vulkan / Metal 커널을 AOT 컴파일해 모바일에 실었던 가장 가까운 선례다. 지금은
활동이 크게 줄었다. 기술보다는 **독자 런타임과 독자 생태계로 고립된 것**이 원인으로 보인다.
TypedPython 은 그래서 자체 텐서 런타임을 만들지 않고 **torch op 로 착지해 기존 생태계에 붙는다.**

## 6. 단계 제안

| 순서 | 작업 | 산출물 | 의존 |
|---|---|---|---|
| 1 | 건전성 게이트 | Pyrefly 출력을 받아 `Any` 유출을 에러로, 금지 목록 위반을 경고/에러로 내는 도구 | 없음 |
| 1b | 빌드 기본 단계로 연결 | PythonMultiplatform Gradle 플러그인이 사용자 파이썬 소스에 게이트를 항상 돌리고, 에러면 빌드 실패 | 1 |
| 2 | typed IR → C 백엔드 (#41) | 프론트엔드·검증기·C 생성·런타임, 데스크톱에서 끝까지 | 없음 (pypackpack 슬롯은 3 의 의존) |
| 3 | Kotlin 직접 호출 | 스텁 타입 기반 C ABI 호출 생성 | 스텁 배선 완료 |
| 4 | 첫 커널 조각 | f16 원소별 연산 또는 softmax 하나를 SPIR-V 로 컴파일해 torchnative `vulkan.rs` 로 실행, 기기에서 일반 파이썬 실행 · torchnative CPU 와 수치 일치, llama.cpp 대비 시간 기록 (§5.8), 커널이 JAX · torch · numpy 없이 CPython 만으로 실행됨 (§5.2) (추정 2~4 주) | torchnative 의 임의 SPIR-V 실행 진입점 |
| 4b | Metal 조각 | 같은 커널을 MSL 로 직접 내 iOS · macOS 에서 수치 일치 | 4, candle-metal 연결 방식 (§8) |
| 5 | 타일 행렬곱 | 행렬 유닛(cooperative matrix, simdgroup_matrix)을 쓰는 타일 matmul, 없는 기기는 SIMT 폴백, 빌드 타임 오토튜닝 (§5.7) (추정 2~4 개월, MLIR 패스 사용 시 1~3 개월) | 4, 4b |
| 6 | 착지 | 커널을 `torch.library` op · `kernels` 번들 항목으로 등록, `transformers` 무수정 사용 | 5 |
| 7 | CPU SIMD | `@compiled` C 백엔드의 벡터 확장 · NEON 경로 (§5.3) | 2 |

각 단계는 AGENTS.md §5·§14 의 TDD 와 측정 테스트 규정을 따른다. 특히 3 은 경계 비용 감소를, 4 와 5 는
upstream 대비 수치 오차와 커널 시간을 기준선으로 박아 둔다. 4 와 5 의 기간은 조사의 추정이지 측정이
아니다.

### 6.1 단계 1 의 현재 상태 (2026-10-03, #16)

- **위치:** `python-multiplatform-ksp/src/main/python/typedpython/`, 테스트는
  `python-multiplatform-ksp/src/test/python/`. 사용자 지시("ksp랑 통합")에 따라 KSP 모듈 안에 둔다.
  KSP 프로세서는 Kotlin 심볼만 보고 파이썬 파일 변경으로는 다시 돌지 않으므로, **실행**은 1b 에서
  Gradle 태스크가 맡는다, KSP 모듈은 소스와 배포(jar 리소스)의 자리다.
- **구현된 규칙:** SPEC N-7. Pyrefly 의 `Any` 유출 kind 6개를 에러로 올리고, Pyrefly 의
  per-expression 타입 리포트(`--report-pysa`)로 사용자 코드 안의 `Any` 식을 찾는다(`any-flow`).
  `cast()` 인자, 버려지는 식 문장의 값, 함수 시그니처 자체는 제외한다.
  이 리포트가 내장 스텁 약 6,900개를 복사하는 단계는 막는다(Windows 제외). 같은 입력(파일과 검색 경로의 내용, 설정,
  Pyrefly 버전, 환경)이면 한 프로세스 안에서 앞의 결과를 다시 쓰고, 프로젝트 빌드는 바뀐 모듈을 한 번에 검사한다(#716).
- **재할당·혼합 컨테이너 (#22):** Pyrefly 1.3.2 는 둘 다 보고하지 않고, 타입 리포트에 대입 대상의
  타입이 없다. 대신 이름을 *읽는* 위치의 타입은 기록한다. 그래서 대입문 바로 뒤에 같은 줄로
  `; x` 를 붙인 사본을 만들어(줄 번호 불변) 한 번 더 돌리고, 그 위치의 타입으로 판정한다. 두 번
  이상 대입되는 이름이나 컨테이너 디스플레이가 있는 파일에서만 돈다. `for` 대상과 컴프리헨션
  변수는 아직 탐침하지 않는다.
- **측정:** 1800줄 합성 모듈에서 plain `pyrefly check` 160–235 ms, 게이트 1.3–1.9 s, 두 번 잰 비율이
  모두 약 8배다. 탐침 패스를 별도 실행으로 붙이면 약 15배(232 ms → 3.6 s, load 41)였다, 합성 모듈의
  `total += ...` 가 탐침 대상이라 두 번째 실행이 돌았기 때문이다. 지금은 탐침 대상이 있으면
  **탐침 사본(과 같은 검사의 나머지 파일)에 대해 Pyrefly 를 한 번만** 돌리고, 에러·`any-flow`·
  타입을 모두 그 한 번에서 읽는다(에러 열은 삽입 길이만큼 왼쪽으로 되돌린다). 같은 합성 모듈에서
  825 ms → 6.2 s, 약 7.6배(load 30, 유효한 측정이 아니다. load 4 초과). 단독 측정이 아니다(두 번째는 load average 18.6). 절대값보다 비율을 기준으로 본다. 차이의
  대부분은 타입 리포트가 typeshed 사본까지 디스크에 쓰는 비용으로 보인다(추정, 미분해). 1b 에서
  빌드마다 돌리기 전에 줄일 대상이다.
- **고정:** Pyrefly `==1.3.2`. 타입 리포트는 Pyrefly 가 버전을 매기는 포맷이지 공개 API 가 아니다.

## 7. 위험

- **Pyrefly 의 외부 API 안정성.** 라이브러리 임베드는 확인 전까지 미룬다 (§4.1).
- **IR 이 표현하지 못하는 코드.** 게이트를 통과한 코드라도 IR 밖의 구문이 있으면 그 함수는 컴파일되지
  않고 인터프리터에 남는다(`Module.skipped`). 그 목록이 IR 확장의 요구사항이 된다.
  그 목록이 2단계 IR 의 요구사항이 된다.
- **등급 2 컴파일러의 규모.** 가장 큰 작업이다. 커널 하나를 끝까지 하는 것(§6 의 4)을 첫 검증
  단위로 삼아 범위를 제한한다.
- **행렬 유닛의 실제 지원 범위.** Adreno 는 신형 칩에서 확장 두 개가 필요하고 Mali 는 대부분 없다.
  SIMT 폴백이 기본 경로가 되는 기기가 많을 수 있다. 기기별 측정 전에는 성능을 약속하지 않는다.
- **오토튜닝에 필요한 실기기.** GPU 계열별 탐색(§5.7)은 기기 팜이나 기기 러너 없이는 못 한다.
  확보 전에는 계열 하나(개발 기기)의 설정표로 시작한다.
- **속도 경쟁력은 아직 주장할 수 없다.** 설계는 상한만 열었다. §5.8 의 기준선 측정 전에는 성능을
  약속하지 않고, 자동 융합(§5.9)이 없으면 모델 전체 속도는 제한된다.
- **MLIR 휠의 변동.** nightly · alpha 이고 3.15t 휠이 없다. 선택적 보조로만 두고 날짜 고정 휠을 쓴다.
  빠져도 SPIR-V 를 직접 내는 경로가 남아야 한다 (§5.4).
- **기본 검사의 오탐.** 검사가 기본값이므로, 오탐 하나가 모든 사용자의 빌드를 막는다. 1b 를 켜기 전에
  이 저장소의 실제 사용자 측 파이썬 코드(`sample/`, pythonx-compose 의 소비 예시)에 게이트를 돌려
  에러 수와 그 원인을 기준선으로 박아 둔다.
- **서드파티 스텁 부재.** 스텁이 없는 의존성을 많이 쓰면 `Any` 출처가 늘어 에러가 잦아진다. 이 경우를
  에러로 둘지, 경계 한 곳의 명시적 캐스트로 해소하게 할지가 채택을 가른다.
- **메모리 기대치.** 타입을 확정한 데이터만 Rust 근처로 간다. `dict`·`str`·일반 클래스 위주의 코드와 인터프리터
  바닥은 크게 줄지 않는다 (§4.3.5).
- **파이썬 의미론과의 괴리.** 금지 목록이 실제 코드에서 얼마나 흔한지 측정해야 한다. 너무 흔하면
  `@compiled` 가 채택되지 않는다.

## 8. 미결 사항 (사용자 결정)

1. ~~`compiled` 의 표기~~, **결정됨 (2026-10-03, 메인테이너):** `compiled` 는 **내장 이름**이다. 패키지
   아래에 두지 않고(`@typedpython.compiled` 아님) import 없이 `@compiled` 로 쓴다. 런타임은 임베디드
   인터프리터 시작 시 `builtins.compiled` 를 설치하고(#42), 일반 CPython 에서는 `typedpython` wheel 의
   `typedpython_builtins.pth` 가 `builtins` 에 없을 때만 항등 함수를 설치한다(런타임이 넣은 것을 덮어쓰지
   않는다). 타입 검사기에는 `__builtins__.pyi` 로 알린다, Pyrefly 1.3.2 는 검색 경로의 그 파일을 추가
   내장으로 읽는다(실측). 모듈 단위 pragma(`# typedpython: compiled`)는 2026-10-30 메인테이너 결정으로 제거했다(#353). `@compiled` 가 컴파일 대상을 표시하는 유일한 수단이다.
2. ~~고정폭 정수의 오버플로 의미~~, **결정됨:** `int` 는 i64 로 컴파일하고 오버플로 시 인터프리터 재실행으로 큰 정수로 승격(의미 보존).
3. ~~pypackpack Cython 슬롯 인터페이스 소유~~, **결정됨:** pypackpack 이 정한다. TypedPython 은 생성한 C 소스, 빌드 플래그, C 를 낸 모듈 목록을 넘긴다. 확장이 원본 소스를 품으므로 별도 `.py` 폴백은 없다(Cython 폐기 후 갱신).
4. ~~GPU 착지를 torchnative 커스텀 op 로 할 것인가~~, **결정됨 (2026-10-04, 메인테이너):** 커널은
   torchnative 장치 계층에서 실행되고 torch op · `kernels` 번들로 착지한다 (§5.6). torchnative 와 정할
   것은 남는다: Metal 커널을 candle-metal 에 붙이는 방식, 등록 경로를 ATen 디스패처와 `kernels`
   리졸버 중 무엇으로 정식화할지, Vulkan f16 · 행렬 유닛을 장치 계층에 넣을지.
5. ~~TypedPython 을 별도 레포로 분리할 것인가~~, **결정됨 (2026-10-02):** PythonMultiplatform 의
   기본 동작. 검사는 기본, 컴파일은 opt-in.
6. 기본 검사에서 빠져나가는 방법을 둘 것인가, 예: 동적 기능이 꼭 필요한 모듈 하나를 `checked` 에서
   빼는 표기. 두지 않으면 보장이 강해지고, 두면 이식이 쉬워진다.
7. §3.1 금지 목록을 `checked` 에서 경고로 둘 것인가, 에러로 둘 것인가.
8. **§5.10 의 "판단 대기" 목록.** 융합, 자동 미분, `vmap`, 변환 합성, 샤딩, TPU · 최신 GPU 성숙도, 내보낸
   산출물의 호환 보장 각각을 "torch 에 맡김" (torch 가 JAX 만큼 성능을 낸다는 근거가 있을 때만),
   "우리가 만든다", "범위 밖" 중 하나로 정한다.
9. ~~메모리와 인터프리터 바닥 (D1~D8)~~, **결정됨 (2026-10-05, 메인테이너):** D1 예, D2 예(조건부), D3 예(조건부),
   D4 아니오, D5 결함 수정(#193), D6 예(앱 배포 빌드만), D7 예, D8 지금은 아니오. 내용은 §4.3.5.
