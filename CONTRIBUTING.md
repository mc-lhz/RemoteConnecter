# 贡献与分支规范

本项目采用「main + dev 双主干」的简化 Git Flow。所有开发与修复都先进入 `dev`，验证通过后再合并到 `main` 发版。

## 分支模型

```
feature/*  bugfix/*
     \      /
      ▼    ▼
         dev          ← 日常集成、自测
          │  PR + merge --no-ff
          ▼
         main         ← 只放可发布版本，只打 tag
```

| 分支 | 命名 | 从哪来 | 合到哪 | 说明 |
| --- | --- | --- | --- | --- |
| `main` | `main` | — | — | 永久分支，只接受来自 `dev` 的合并 |
| `dev` | `dev` | `main` | `main` | 永久分支，所有改动的集成入口 |
| 功能 | `feature/<scope>-<issue>-<desc>` | `dev` | `dev` | 新功能 |
| 修复 | `bugfix/<scope>-<issue>-<desc>` | `dev` | `dev` | 缺陷修复 |

项目**不设** `hotfix/*`、`release/*`，也**不设** `chore/*`、`docs/*`、`refactor/*` 等杂项分支。杂项改动并入相关 `feature/*`，或作为 `dev` 上的小提交通过 PR 合入。

### 生产问题处理

生产缺陷同样走 `bugfix/*`：从 `dev` 切出、修完合回 `dev`，再由 `dev` 合并到 `main` 发版。**不允许绕过 `dev` 直接修改 `main`，也不允许从 `main` 切出紧急分支。**

## 分支命名规则

- 全小写，使用 kebab-case（短横线连接）。
- 格式：`<类型>/<范围>-<issue号>-<简述>`。
- `scope` 使用模块名：`main`、`term`、`screen`、`files`、`monitor`、`update`、`bilimusic`、`plugins`。
- 一个分支只做一件事。
- 禁止使用环境名、流水号或临时名，例如 `Win7`、`auto-dev-2`、`temp`、`term_temp`。
- 合并后立即删除分支，**禁止复用已合并分支继续提交**。

示例：

```
feature/screen-142-adaptive-quality
feature/term-150-multi-session
bugfix/term-188-osc52-clipboard
bugfix/files-201-upload-path
```

## 提交信息

沿用 Conventional Commits：

```
feat(screen): 画质预设新增自动模式
fix(term): 修复会话重复恢复
docs: 补充构建注意事项
```

- `type` 常用 `feat`、`fix`、`docs`、`refactor`、`perf`、`build`。
- `scope` 使用模块名，尽量必填。
- 一次提交只做一件事，说明「为什么」而不只是「改了什么」。

> 关于「不设杂项分支」：`docs:`、`refactor:` 等提交类型仍然保留，只是不再单独为它们开分支。

## 合并策略

| 流向 | 方式 |
| --- | --- |
| `feature/*` / `bugfix/*` → `dev` | 提交 Pull Request，使用 **Squash merge** |
| `dev` → `main` | 提交 Pull Request，使用 **Merge commit（--no-ff）**，随后打 tag |

- 合并前先 `git fetch origin` 并 `git rebase origin/dev`，保持分支最新。
- 禁止本地 `git merge origin/xxx` 直接把远程分支混入主干，统一通过 PR 合并。
- 合并后删除源分支。

## 发版

- 正式版：`vX.Y.Z`，例如 `v1.8.0`。
- 预发布：`vX.Y.Z-beta.N`，例如 `v1.8.0-beta.1`。
- 版本 tag **只打在 `main`** 上。
- 流程：`dev` → PR → `main` → 打 tag → 推送 tag。

```powershell
git switch main
git pull --ff-only
git tag v1.8.0
git push origin v1.8.0
```

## 分支保护

仓库应在 GitHub 上为 `main` 和 `dev` 启用以下规则：

| 规则 | main | dev |
| --- | --- | --- |
| 禁止直接 push | 必须 | 必须 |
| 禁止强制推送 | 必须 | 必须 |
| 必须通过 Pull Request | 必须 | 必须 |
| CI 检查通过 | 必须 | 必须 |
| 至少 1 人 Review | 建议 | 可选 |
| 合并后自动删除 head 分支 | 必须 | 必须 |

单人开发时 Review 可自行勾选确认，但 **PR、CI、自动删分支** 三项必须保留。

## 日常流程

```powershell
# 1. 从最新的 dev 切出工作分支
git switch dev
git pull --ff-only
git switch -c feature/screen-142-adaptive-quality

# 2. 开发并提交
git add -A
git commit -m "feat(screen): 新增自适应画质"

# 3. 同步并推送
git fetch origin
git rebase origin/dev
git push -u origin feature/screen-142-adaptive-quality

# 4. 在 GitHub 开 PR 到 dev，CI 通过后 Squash merge，分支自动删除
```

## CI

`.github/workflows/ci.yml` 会在所有发往 `main` / `dev` 的 PR 以及推送到 `dev` 的提交上执行 Python 语法检查。后续补充自动化测试后，请把测试命令加入该工作流，并保留「CI 通过」这一合并门禁。
