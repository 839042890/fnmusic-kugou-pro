# CI：GitHub Actions 测试口径

工作流文件：`.github/workflows/tests.yml`。
触发：`push`（`main`、`codex/**`）、`pull_request`、`workflow_dispatch`。
Job `tests` 在 `ubuntu-latest` 上用 Python 3.12 以普通用户跑仓库自带的 `tests/test_*.py`。

> **现状**：仓库当前尚未 push，CI 无法实跑。工作流与本文只经过「YAML 可解析 +
> 本地同命令跑通」验证；**CI 实跑待 push 后确认**，在此之前不要声称「CI 已通过」。

## 依赖：钉 manylinux2014 轮，再离线安装（1.3.8 起）

```sh
python -m pip install -U pip
python -m pip download -r app/proxy/requirements.lock \
  --require-hashes --only-binary=:all: \
  --platform manylinux2014_x86_64 --python-version 3.12 --implementation cp \
  --abi cp312 --dest wheelhouse
python -m pip install --no-index --find-links wheelhouse \
  -r app/proxy/requirements.lock --require-hashes
```

**为什么不再直接 `pip install -r requirements.lock --require-hashes`**

- `requirements.lock` 只收录了 `manylinux2014` 轮子的 hash（fnOS 的 glibc 较旧，
  pip 本来就会选这个轮）。
- GitHub runner 的 glibc 较新（2.39），pip 会优先挑
  `pydantic_core-2.50.5-cp312-cp312-manylinux_2_28_x86_64.whl` —— 同一版本、
  同一来源 PyPI，只是构建基线不同。锁文件里没有该轮的 hash，`--require-hashes`
  直接报「hash 缺失」，job 挂在安装步骤，与代码无关。
- 解法是让 pip **只下** `manylinux2014` 轮：`--platform manylinux2014_x86_64`
  + `--abi cp312` 显式钉住平台，下载阶段仍校验 hash；随后 `--no-index` 只从
  `wheelhouse` 离线安装，保证装的就是下到的那批轮子。
- **不改锁文件**：`manylinux_2_28` 轮的 hash 需要独立核对后经评审补入，
  不在 CI 修正里顺带做。若将来决定改用 2_28 轮，改的是锁文件本身，而不是放宽
  `--require-hashes`。

**本地等价命令**（用仓库现成的 Python 建临时 venv 跑两步）：

```sh
PY=/vol1/@appcenter/fnmusic_kugou_pro/.venv-proxy/bin/python3.12
$PY -m venv /tmp/ci-venv
/tmp/ci-venv/bin/python -m pip install -U pip
/tmp/ci-venv/bin/python -m pip download -r app/proxy/requirements.lock \
  --require-hashes --only-binary=:all: \
  --platform manylinux2014_x86_64 --python-version 3.12 --implementation cp \
  --abi cp312 --dest /tmp/ci-wheelhouse
/tmp/ci-venv/bin/python -m pip install --no-index --find-links /tmp/ci-wheelhouse \
  -r app/proxy/requirements.lock --require-hashes
```

**阴性对照（改 hash 必败）**：把锁文件复制到 `/tmp`，改掉任一 `--hash=sha256:...`
的值（仓库里的锁文件不动），用同样的 `pip download` 命令跑，应得到
`ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE`、
rc=1。说明这两步的 hash 校验是真生效的，不是被平台参数绕过去。

## YAML 写法

工作流的 `on:` 必须加引号（`"on":`）。YAML 1.1 解析器（PyYAML）会把裸 `on`
解析成布尔 `True`，导致「解析通过」却实际丢了触发条件；加引号后两种解析器都读到字符串。

## 判定口径

- **门禁 = 除 `test_pipeline.py` 外的全部脚本**：逐个运行，退出码 0 才过；
  任一脚本 rc≠0 → 汇总步骤失败 → job 失败。
- **`test_pipeline.py` 是 flaky，不作为门禁**：单独一步、`continue-on-error: true`，
  rc 与汇总行照样写进 Job Summary，但不让 job 失败。依据是历史抖动——
  同一命令重复跑出现过 37 通过/6 失败、36 通过/7 失败，失败项复跑又会 PASS
  （见 `AGENTS.md` 基线说明）。
- **汇总**：每个脚本的 rc 与 `PASS=` / `结果` 行以表格写进
  `$GITHUB_STEP_SUMMARY`（job 页面 Summary 标签可见）。

## 以普通用户运行

runner 默认就是非 root 用户；工作流第一步显式检查 `id -u`，为 0 直接失败。
不要给测试步骤加 `sudo`：`test_local_first` 等脚本按普通用户设计，
root 下会出现与代码无关的「假失败」（例如对属主/权限的断言）。

## `TMPDIR=/dev/shm`

测试大量使用 `tempfile.mkdtemp()`；工作流把 `TMPDIR` 指到 `/dev/shm`
（runner 上就是 tmpfs），与本地验证口径一致。单跑：

```sh
PYTHONPATH= TMPDIR=/dev/shm python tests/test_xxx.py
```

在装了 trim.hermes 的机器上本地复跑时，还要去掉宿主注入的 app 路径变量：

```sh
env -u TRIM_PKGETC -u TRIM_PKGVAR -u TRIM_PKGHOME PYTHONPATH= TMPDIR=/dev/shm python tests/test_xxx.py
```

## 本地等价命令（整套）

```sh
cd <repo>
python3.12 -m venv /tmp/ci-venv
/tmp/ci-venv/bin/python -m pip download -r app/proxy/requirements.lock \
  --require-hashes --only-binary=:all: \
  --platform manylinux2014_x86_64 --python-version 3.12 --implementation cp \
  --abi cp312 --dest /tmp/ci-wheelhouse
/tmp/ci-venv/bin/python -m pip install --no-index --find-links /tmp/ci-wheelhouse \
  -r app/proxy/requirements.lock --require-hashes

failed=0
for t in tests/test_*.py; do
  [ "$t" = tests/test_pipeline.py ] && continue
  out=$(PYTHONPATH= TMPDIR=/dev/shm /tmp/ci-venv/bin/python "$t" 2>&1); rc=$?
  echo "== $t rc=$rc :: $(printf '%s\n' "$out" | grep -E '^(结果|test_|PASS=)|  通过 [0-9]' | tail -n 1)"
  [ "$rc" -ne 0 ] && failed=1
done

# flaky：只记录，不参与判定
PYTHONPATH= TMPDIR=/dev/shm /tmp/ci-venv/bin/python tests/test_pipeline.py
echo "pipeline rc=$?"

exit "$failed"
```

## 跳过的脚本（2026-12-22 第一次实跑后补）

- `test_pipeline.py`：基线不稳（flaky），不作为门禁；
- `test_package_hygiene.py`、`test_persist_dirs.py`：需要本地构建产物（`out/*.fpk`、`app.tgz`），
  而仓库按 `.gitignore` 不入库产物，干净 checkout 上这两条必然 rc=1
  （实测 `找不到 .fpk` / `53 通过 / 1 失败`）。
  需要它们时在本地 `tools/build.sh` 后跑。
