# read-supervisor —— 监督 AI 阅读的脚本

AI 声称「读完了这篇文献」时，往往只是 grep 了几个关键词、head 了几行就交差。
本脚本把这种不可观测的「阅读」降级为**可审计的物理接触指标**：

> 某一行内容是否进入过某条命令的 **stdout（AI 可见输出）**。

它根据 AI 实际执行过的 shell 命令，还原它到底「读到了哪些行」，
并生成逐行高亮的可视化报告，量化 **读了多少、读了哪些片段**。

## 核心区分

两条命令永远不相等：

```bash
cat paper.txt              # 全文进入输出 -> 算读全文
grep -c "医疗" paper.txt   # 只输出数字 3  -> 一个字都没读
wc -l paper.txt            # 只输出行数      -> 没读内容
```

## 用法

```bash
# 事后审计：一次性解析一批历史命令
python3 read_supervisor.py audit -t paper.txt -c commands.log -o report.html

# 实时监督：监听一个命令日志文件，报告每 2 秒自动刷新（浏览器打开即看）
python3 read_supervisor.py watch -t paper.txt -l ~/.ai_cmd.log -o report.html
```

原文支持 `txt` / `markdown` / `pdf`（pdf 需安装 `poppler-utils` 的 `pdftotext`）。

## 报告长什么样

打开 `report.html`，你会看到：

- **覆盖率卡片**：总行数 / 已读行数 / 覆盖率 % / 已读片段数 / 未读行数；
- **逐行覆盖条**：一整条按行着色的概览（绿色=已读，灰=未读）；
- **正文逐行标注**：未读行灰色、已读行绿色（越深=读的次数越多），
  关键词命中行带橙色标记、脚本读取行带紫色标记，悬停行号可见来源命令；
- **已读片段清单**：每个连续区间 + 行数 + 来源命令；
- **命令明细表**：每条命令的判定（读了几行 / 未读内容 / 范围不确定）+ 说明。

## 支持识别的命令

| 命令 | 还原方式 |
| --- | --- |
| `cat` / `nl` / `bat` | 全文 |
| `head -N` / `tail -N` / `tail -n +N` | 首 / 尾 N 行 |
| `sed -n 'A,Bp'` / `sed 'A,Bd'` | 区间 / 删除后的保留行 |
| `awk 'NR>=A && NR<=B'` 等 | NR/FNR 行号条件 |
| `grep` / `egrep` / `rg` | 命中行 + `-A/-B/-C` 上下文；`-i/-v/-w/-F` |
| `python3 -c "..."` | 启发式提取 `readlines()[A:B]` 等切片，否则标注「范围不确定」 |
| `less` / `more` / `vim` | 标注「交互式分页，无法追踪」 |
| `wc` / `ls` / `file` / `grep -c` / `grep -l` | **仅元数据/计数，不算读** |
| 管道 `cat F \| head -N` / `\| grep` / `\| wc -l` | 按末端输出收缩 / 降级 |

## 能力边界（务必阅读）

1. 本脚本统计的是**「内容是否进入可见输出」**，不是语义理解。
   `grep 命中行` 只能说明 AI 看到了含关键词的行，不等于它读懂了上下文。
2. **交互式分页**（`less` 等）与**复杂 python 脚本**无法静态还原，会如实标注为
   「范围不确定」并列入命令明细，需要人工复核——这本身也是防糊弄的重要信号。
3. 若要「AI 声称读完」的判据更强，建议把覆盖率阈值 + 「grep 命中行占比」
   结合起来看：高覆盖但几乎全是 grep 命中，仍是「扫关键词」式阅读。

## 命令日志怎么来

脚本只负责「消费命令流」，日志来源任选其一：

1. **手动整理 / history 导出**（推荐先用这个跑通）：
   ```bash
   history -n > commands.log      # bash：去掉编号
   fc -ln -100 > commands.log     # zsh
   ```
2. **交互 shell 自动记录**（zsh `preexec` 钩子，实时监督用）：
   ```zsh
   # 加到 ~/.zshrc
   preexec() { print -r -- "$1" >> ~/.ai_cmd.log }
   ```
   bash 用户可用 `PROMPT_COMMAND` + `trap DEBUG` 实现类似效果。
3. **Agent hook**：Claude Code / Cursor 等可通过其 hook 机制，在每次
   Bash 工具执行前把命令追加到日志文件，再配合 `watch` 模式实时监督。

## 开发与测试

```bash
python3 -m unittest test_read_supervisor -v   # 25 个用例，标准库，无需装依赖
```

目录结构：

```
read_supervisor.py        核心脚本（标准库，无第三方依赖）
test_read_supervisor.py   单元测试
example/
  paper.txt               示例文献
  commands.log            示例「敷衍式阅读」命令日志
  report.html             生成的演示报告
```
