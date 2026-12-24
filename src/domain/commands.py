"""コマンド文字列と規則から、承認または禁止の対象を判定する。"""

import re

# ---- ヒアドキュメント ----
# メモに「rm -r ...」と書いただけで承認を求めないよう、cat・tee でファイル（か画面）に書くだけの
# ヒアドキュメントの本文は調べない。本文が実行されうる書き方は、これまでどおり本文も調べる。
# - 受け手が cat・tee 以外（bash・ssh・python など）、パイプでほかのコマンドに渡す
# - 引用符・$( )・( )・{ }・if や for などの中にある（ssh '...' の中身や、後ろの | bash に渡るもの）
# - 区切りを引用していない本文に $( ) か ` がある（書く前にコマンドとして実行される）
# - 書いたファイルを、同じコマンドのほかの場所で使う（cat > run.sh <<EOF ... EOF; bash run.sh）
# 読み切れない書き方が 1 か所でもあれば、何も除かず全文を調べる。


class _Unreadable(Exception):
    """シェルの書き方を読み切れなかった。"""


# <<EOF・<<'EOF'・<<"EOF"・<<\EOF・<<-EOF（-は本文の行頭のタブを除く）
_HEREDOC_OP = re.compile(r"<<(-?)[ \t]*(?:'([\w.-]+)'|\"([\w.-]+)\"|\\([\w.-]+)|([\w.-]+))(?=[\s;&|<>()]|$)")
# ${VAR}・${VAR:-x} のような単純なもの。引用符や $( ) を含むものは読まない
_PARAM = re.compile(r"\$\{(?:[^{}'\"`\\$()]|\$\w+)*\}")
# いちばん外側に出てきたら、ヒアドキュメントがどこに渡るか読み切れない語。if・for などはコマンドの位置だけ見る
# （fi・done・esac は必ず区切りのあとに来るので、echo done のような引数と分けられる）
_RESERVED = re.compile(
    r"(?<![^\s;&|])(\{|\}|function|coproc|exec|alias)(?![^\s;&|])"
    r"|(?:^|[;&|\n])\s*(?:!\s+)?(if|then|else|elif|fi|while|until|for|select|do|done|case|esac)(?![^\s;&|])"
)
_PATH = r"(?:[\w./~+@%:,=-]|\$\w+|\$\{\w+\})+"
_DATA_COMMAND = re.compile(r"\s*(cat|tee)(?=\s|$)")
_DATA_ARG = re.compile(rf"\s*\d?>&\d|\s*\d?>>?\s*({_PATH})|\s+({_PATH})")
# ヒアドキュメントのコマンドの前後に来てよい区切り（パイプは不可）
_SEP_BEFORE = {"\n", ";", "&&", "||", "&"}
_SEP_AFTER = {"\n", ";", "&&", "||"}


def _scan(command):
    """コマンドを先頭から読み、(骨組み, 区切り, ヒアドキュメント) を返す。

    骨組みは command と同じ長さで、引用符・$( )・( )・コメント・ヒアドキュメントの本文の中を \\0 で埋めたもの
    （いちばん外側の構造だけが残る）。区切りは、いちばん外側の ; & && || | 改行の (始まり, 終わり, 種類)。
    """
    n = len(command)
    skel = list(command)
    seps = []
    docs = []
    pending = []  # 本文をまだ読んでいないヒアドキュメント（次の改行のあとに本文が来る）
    stack = []  # いま中にいるもの: ' $' " $( (
    i = 0
    while i < n:
        start, top = i, (stack[-1] if stack else None)
        c, two = command[i], command[i : i + 2]
        if top in ("'", "$'"):
            if c == "\\" and top == "$'":
                i += 2
            else:
                if c == "'":
                    stack.pop()
                i += 1
        elif c == "`":
            raise _Unreadable  # `...` は入れ子の引用符の扱いが込み入るので読まない
        elif top == '"':
            if c == "\\":
                i += 2
            elif c == '"':
                stack.pop()
                i += 1
            elif two == "${":
                i = _param_end(command, i)
            elif two == "$(":
                stack.append("$(")
                i += 2
            else:
                i += 1
        # ここから下は、コマンドとして読む場所（いちばん外側か $( ) ( ) の中）
        elif c == "\\":
            i += 2
        elif c == "'" or c == '"':
            stack.append(c)
            i += 1
        elif two == "$'":
            stack.append("$'")
            i += 2
        elif two == "${":
            i = _param_end(command, i)
        elif two == "$(" or c == "(":
            stack.append("$(" if c == "$" else "(")
            i += len(stack[-1])
        elif c == ")":
            if top not in ("$(", "("):
                raise _Unreadable
            stack.pop()
            i += 1
        elif c == "#" and (i == 0 or command[i - 1] in " \t\n;&|()<>"):
            i = _line_end(command, i)
            skel[start:i] = "\0" * (i - start)
        elif command.startswith("<<<", i):
            i += 3
        elif two == "<<":
            m = _HEREDOC_OP.match(command, i)
            if stack or not m:
                raise _Unreadable
            delim = next(d for d in m.groups()[1:] if d)
            pending.append({"op": m.span(), "delim": delim, "strip_tabs": bool(m[1]), "quoted": not m[5]})
            i = m.end()
        elif c == "\n":
            if stack and pending:
                raise _Unreadable
            if not stack:
                seps.append((i, i + 1, "\n"))
            if pending:
                end = _read_bodies(command, i + 1, pending)
                skel[i + 1 : end] = "\0" * (end - i - 1)
                docs += pending
                pending = []
                i = end
            else:
                i += 1
        else:
            token = next(t for t in ("&&", "||", "|&", ";;", "&>", ">&", ">>", ">|", "<&", "<>", c) if command.startswith(t, i))
            if not stack and token in ("&&", "||", "|&", ";;", ";", "|", "&"):
                seps.append((i, i + len(token), token.replace("|&", "|").replace(";;", ";")))
            i += len(token)
        i = min(i, n)
        if top or stack:
            skel[start:i] = "\0" * (i - start)
    if stack or pending:
        raise _Unreadable
    return "".join(skel), seps, docs


def _line_end(command, pos):
    end = command.find("\n", pos)
    return len(command) if end < 0 else end


def _param_end(command, i):
    m = _PARAM.match(command, i)
    if not m:
        raise _Unreadable
    return m.end()


def _read_bodies(command, pos, pending):
    """pos から pending の本文を順に読み、それぞれに本文の範囲を付ける。最後の終わりの行の末尾を返す。"""
    for doc in pending:
        body_start = pos
        while True:
            if pos > len(command):
                raise _Unreadable  # 終わりの行が無い
            end = _line_end(command, pos)
            line = command[pos:end]
            if (line.lstrip("\t") if doc["strip_tabs"] else line) == doc["delim"]:
                doc["body"] = (body_start, pos)
                break
            # 区切りを引用しない本文では、行末の \ で次の行とつながり、終わりの行の位置が変わる
            if not doc["quoted"] and line.endswith("\\"):
                raise _Unreadable
            pos = end + 1
        pos = end + 1
    return end


def _data_targets(text):
    """text（ヒアドキュメントを受けるコマンド）が cat・tee で書くだけなら書き先の一覧を、それ以外なら None を返す。"""
    m = _DATA_COMMAND.match(text)
    if not m:
        return None
    targets, pos = [], m.end()
    while text[pos:].strip():
        arg = _DATA_ARG.match(text, pos)
        if not arg:
            return None
        if arg[1] or (arg[2] and m[1] == "tee" and not arg[2].startswith("-")):
            targets.append(arg[1] or arg[2])
        pos = arg.end()
    return targets


def strip_data_heredocs(command: str) -> str:
    """cat・tee でファイル（か画面）に書くだけのヒアドキュメントの本文を除いたコマンドを返す。"""
    try:
        skel, seps, docs = _scan(command)
    except _Unreadable:
        return command
    if _RESERVED.search(skel):
        return command
    spans = []
    for doc in docs:
        (op_start, op_end), (body_start, body_end) = doc["op"], doc["body"]
        before = [sep for sep in seps if sep[1] <= op_start]
        after = next(sep for sep in seps if sep[0] >= op_end)
        if (before and before[-1][2] not in _SEP_BEFORE) or after[2] not in _SEP_AFTER:
            continue
        start, end = before[-1][1] if before else 0, after[0]
        targets = _data_targets(skel[start:op_start] + " " + skel[op_end:end])
        if targets is None:
            continue
        if not doc["quoted"] and re.search(r"\$\(|`", command[body_start:body_end]):
            continue
        rest = command[:start] + command[end:body_start] + command[body_end:]
        if any((target.rstrip("/").rsplit("/", 1)[-1] or target) in rest for target in targets):
            continue
        spans.append((body_start, body_end))
    for body_start, body_end in reversed(spans):
        command = command[:body_start] + command[body_end:]
    return command


# ---- 読むだけのコマンドの引数 ----
# grep -n "nohup" のような検索語や、ls outputs/nohup.log のようなパスで承認を求めないよう、
# 読むだけのコマンドの引数は、承認を待つ規則では調べない。
# $( )・` `・<( ) のある部分や、ほかのコマンド（シェル・xargs・ssh など）に渡りうる書き方は、そのまま調べる。
_READ_ONLY = {"grep", "egrep", "fgrep", "rg", "ag", "ls", "cat", "head", "tail", "wc", "stat", "file", "du", "df", "diff"}
_PASSES_ON = re.compile(r"(?<![\w./-])(sh|bash|zsh|dash|eval|source|exec|xargs|parallel|ssh|python3?|perl|ruby|node)(?![\w./-])")
_COMMAND_WORD = re.compile(r"\s*(?:\w+=\S*\s+)*(?:\S*/)?([\w.-]+)")


def strip_read_only_args(command: str) -> str:
    """読むだけのコマンドの引数を除いたコマンドを返す。読み切れなければ、そのまま返す。"""
    try:
        skel, seps, _ = _scan(command)
    except _Unreadable:
        return command
    if _RESERVED.search(skel) or _PASSES_ON.search(skel):
        return command
    starts = [0, *(end for _, end, _ in seps)]
    ends = [*(start for start, _, _ in seps), len(command)]
    for start, end in reversed(list(zip(starts, ends))):
        segment = command[start:end]
        word = _COMMAND_WORD.match(skel, start, end)
        if not word or word[1] not in _READ_ONLY or re.search(r"\$\(|`|<\(", segment):
            continue
        command = command[:word.end()] + command[end:]
    return command


# ---- 実験ラッパーでの起動 ----
# nohup /bin/sh <ROOT>/bin/agent-experiment /…/result.json -- 実験のコマンド > log 2>&1 & のような、
# いちばん外側の 1 つのコマンドを、裏での実行や GPU の規則から外す。ssh '...' の中のような書き方は外さない。
def launch_pattern(wrapper: str):
    return re.compile(
        r"\s*(?:\w+=\S*\s+)*(?:(?:nohup|setsid)\s+(?:-\S+\s+)*)*(?:\w+=\S*\s+)*"
        rf"(?:(?:/usr)?/bin/(?:da)?sh\s+|sh\s+)?['\"]?{re.escape(wrapper)}['\"]?\s+(?P<result>\S+)\s+--\s+\S"
    )


def experiment_launches(command: str, wrapper: str):
    """監視対象の起動範囲と結果の保存先を、後ろから順に返す。"""
    try:
        skel, seps, _ = _scan(command)
    except _Unreadable:
        return
    if _RESERVED.search(skel):
        return
    starts = [0, *(end for _, end, _ in seps)]
    ends = [*(start for start, _, _ in seps), len(command)]
    launch = launch_pattern(wrapper)
    for start, end in reversed(list(zip(starts, ends))):
        # 区切りは骨組みで決め、ラッパーのパスの引用符も読めるよう、照合は元の文で行う
        if match := launch.match(command, start, end):
            yield start, end, match["result"]


def strip_experiment_launches(command: str, wrapper: str) -> str:
    for start, end, _ in experiment_launches(command, wrapper):
        command = command[:start] + command[end:]
    return command


def match(command: str, rules: list[dict], wrapper: str | None) -> dict | None:
    """最初に当たった規則を返す（当たらなければ None）。データとして書くだけのヒアドキュメントの本文は調べない。

    承認を待つ規則には、読むだけのコマンドの引数も除いたものを当てる。
    experiment = true の規則には、さらに実験ラッパーでの起動も除いたものを当てる（実行させない規則でも）。
    """
    command = strip_data_heredocs(command)
    lenient = strip_read_only_args(command)
    # 定期実行には監視スレッドがないため、実験ラッパーによる例外を適用しない。
    launches = strip_experiment_launches(lenient, wrapper) if wrapper else lenient

    def target(rule):
        if rule.get("experiment"):
            return launches
        return command if rule["action"] == "deny" else lenient

    return next((rule for rule in rules if re.search(rule["pattern"], target(rule))), None)
