#!/usr/bin/env python3
"""telemetry-prefilter: is this git diff worth a telemetry hygiene review?

Reads a staged, working-tree or branch diff, looks only at ADDED lines, and reports
which files touch telemetry-relevant constructs: exception handling, logging, async
or worker hand-offs, HTTP / data-store / messaging calls, tracing and metrics, and
sensitive values next to an output statement.

It never judges a line. It answers one question: is there anything in this change
that a reviewer (a person or the telemetry-hygiene agent) should look at?

Usage
  telemetry-prefilter.py                  this branch vs the default branch (merge-base)
  telemetry-prefilter.py --staged         what is staged for commit
  telemetry-prefilter.py --worktree       uncommitted changes (staged and unstaged) vs HEAD
  telemetry-prefilter.py --base develop   this branch vs another base branch
  telemetry-prefilter.py --range A..B     an explicit range
  ... --exit-code                         exit 10 when something relevant is found
  ... --format json                       machine-readable output
  ... --max-lines N                       lines listed per file (default 20, 0 = all)

Exit codes
  0   nothing relevant, or something relevant without --exit-code
  10  something relevant and --exit-code was given
  2   usage or git error

Output
  Nothing relevant: one line goes to stderr; stdout stays empty in text format and
  holds an empty result in json format.
  Otherwise: a per-file summary on stdout. Lines matched as "sensitive" are listed
  by line number only, so this script never copies a possible secret into hook or
  CI output.

Scope
  Each changed path is treated as full, secrets-only or skip. A repository overrides
  the built-in defaults with a fenced block in a root .telemetry-rules.md:

      ```telemetry-scope
      skip          tests/**
      secrets-only  .github/workflows/**
      full          src/**
      ```

  The first matching line wins, and repository lines are tried before the defaults.
  Globs: ** crosses directories, * and ? stay inside one path segment.

Standard library only. Python 3.8+.
"""

import argparse
import json
import os
import re
import subprocess
import sys

EXIT_RELEVANT = 10
EXIT_ERROR = 2
TREATMENTS = ("full", "secrets-only", "skip")
MAX_TEXT = 140

CODE_EXTENSIONS = {
    ".cs", ".fs", ".vb", ".java", ".kt", ".kts", ".scala", ".groovy", ".go", ".py",
    ".rb", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".php", ".rs", ".swift",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".mm", ".ex", ".exs", ".dart",
}

# Tried in order after any repository rules. Anything unmatched is "full" when its
# extension is a code extension and "skip" otherwise.
DEFAULT_SCOPE = [
    # vendored and build output
    ("skip", "**/node_modules/**"), ("skip", "**/vendor/**"), ("skip", "**/dist/**"),
    ("skip", "**/bin/**"), ("skip", "**/obj/**"), ("skip", "**/.venv/**"),
    ("skip", "**/__pycache__/**"),
    # generated code
    ("skip", "**/*.g.cs"), ("skip", "**/*.Designer.cs"), ("skip", "**/*.generated.*"),
    ("skip", "**/*_pb2.py"), ("skip", "**/*.pb.go"), ("skip", "**/*.min.js"),
    # tests
    ("skip", "**/test/**"), ("skip", "**/tests/**"), ("skip", "**/__tests__/**"),
    ("skip", "**/*Tests/**"), ("skip", "**/*.Tests.*/**"), ("skip", "**/*Tests.cs"),
    ("skip", "**/*Test.java"), ("skip", "**/*Test.kt"), ("skip", "**/*_test.go"),
    ("skip", "**/*_test.py"), ("skip", "**/test_*.py"), ("skip", "**/*.test.*"),
    ("skip", "**/*.spec.*"),
    # CI definitions and shell: only secrets reaching output matter there
    ("secrets-only", ".github/workflows/**"), ("secrets-only", ".github/actions/**"),
    ("secrets-only", ".gitlab-ci.yml"), ("secrets-only", "azure-pipelines*.yml"),
    ("secrets-only", ".circleci/**"), ("secrets-only", "**/Jenkinsfile"),
    ("secrets-only", "**/*.sh"), ("secrets-only", "**/*.bash"),
    ("secrets-only", "**/*.ps1"),
]

# Construct families looked for on added lines of "full" files. These are deliberately
# broad: the worst telemetry defects are things that are missing (a catch with no log,
# a worker with no span), so the filter keys on where such a defect could live.
FAMILIES = [
    ("exceptions", r"""
        \bcatch\b | ^\s*except\b | \brescue\b | \.catch\s*\( | \brecover\s*\(\s*\)
      | \bthrow\s+[A-Za-z_]\w*\s*; | ^\s*raise\s+\w+\s*$
    """),
    ("logging", r"""
        (?i:\b(?:\w*logger|_*log|logging)\s*\??\.\s*
            (?:log\w*|trace|debug|info\w*|warn\w*|error\w*|fatal\w*|critical|verbose
               |exception|write\w*|print\w*)\s*\()
      | \bBeginScope\b | \bLogContext\b | \bLoggerMessage\b | \bILogger\b | \bMDC\.
      | \bconsole\.(?:log|error|warn|info|debug|trace)\s*\(
      | \bConsole\.(?:Error\.|Out\.)?Write(?:Line)?\s*\(
      | \bSystem\.(?:out|err)\.print | \bfmt\.F?[Pp]rint | \bslog\. | \bzap\.
      | \blogrus\. | \bprint\s*\( | \be?println!?\s*\(
    """),
    ("async", r"""
        \bTask\.(?:Run|Factory\.StartNew)\b | \bThreadPool\. | \bnew\s+Thread\s*\(
      | \.ContinueWith\s*\( | \bBackgroundService\b | \bIHostedService\b
      | \bChannel(?:Reader|Writer)?< | \bParallel\.(?:For|ForEach|ForEachAsync|Invoke)\b
      | ^\s*_\s*=\s*.*\w+Async\s*\( | \bPeriodicTimer\b | \bIServiceScopeFactory\b
      | \bsetTimeout\s*\( | \bsetInterval\s*\( | \bnew\s+Worker\s*\(
      | \bqueueMicrotask\s*\( | \bprocess\.nextTick\s*\(
      | \basyncio\.(?:create_task|ensure_future|gather|to_thread)\b
      | \bthreading\.Thread\b | \b(?:Thread|Process)PoolExecutor\b
      | \brun_in_executor\b | \.apply_async\s*\( | \.delay\s*\(
      | \bCompletableFuture\b | \bExecutorService\b | @Async\b | @Scheduled\b
      | \bgo\s+(?:func\b|[\w.]+\s*\() | \bGlobalScope\b | \blaunch\s*\{
    """),
    ("http", r"""
        \bHttpClient\b | \bIHttpClientFactory\b | \bHttpRequestMessage\b
      | \bCreateClient\s*\(
      | \.(?:Get|Post|Put|Patch|Delete|Send)(?:AsJson|String|Stream)?Async\s*\(
      | \bfetch\s*\( | \baxios\b
      | \brequests\.(?:get|post|put|patch|delete|request|Session)\b | \bhttpx\.
      | \baiohttp\. | \burllib\b | \bhttp\.(?:Get|Post|NewRequest|Client)\b
      | \bRestTemplate\b | \bWebClient\b | \bOkHttpClient\b | \bFeignClient\b
      | \bRestClient\b | \bgrpc\b | \bWebSocket\w*
    """),
    ("data", r"""
        \bDbContext\b | \bSaveChanges(?:Async)?\s*\(
      | \bExecute(?:Sql\w*|Reader|Scalar|NonQuery|Update|Delete)(?:Async)?\s*\(
      | \b(?:Npgsql|Sql|Db|MySql|Oracle)(?:Command|Connection)\b
      | \bQuery(?:First|Single|Multiple)?(?:OrDefault)?Async\s*\(
      | \bIAmazonDynamoDB\b | \bDynamoDB\w* | \bIAmazonS3\b
      | \b(?:Put|Get|Delete)Object(?:Async)?\b | \bBlob(?:Service|Container)?Client\b
      | \bIDistributedCache\b | \bIConnectionMultiplexer\b | \bStackExchange\.Redis\b
      | \bcursor\.execute | \bsession\.(?:query|execute|commit|add)\b | \bprisma\.
      | \bmongoose\. | \bMongoClient\b | \bsql\.(?:Open|DB)\b | \bJdbcTemplate\b
      | \bEntityManager\b | @(?:Query|Transactional)\b | \bboto3\b
    """),
    ("messaging", r"""
        (?i:\bkafka\w*) | \bProduce(?:Async)?\s*\( | \bConsume(?:Async)?\s*\(
      | \bIConsumer< | \bIProducer< | \bIAmazonSQS\b
      | \bIAmazonSimpleNotificationService\b
      | \b(?:Send|Receive)Message(?:Batch)?(?:Async)?\s*\( | \bPublish(?:Async)?\s*\(
      | \bServiceBus\w+ | \bEventHub\w+ | \bEventBridge\w* | \bCloudEvent\b
      | \bBasicPublish\b | \bBasicConsume\b | @(?:Kafka|Rabbit|Sqs|Jms)Listener\b
      | \bchannel\.(?:publish|consume|sendToQueue)\b | \bMassTransit\b | \bIBus\b
      | \bOnHandle\s*\(
    """),
    ("telemetry", r"""
        \bActivity(?:Source|Context|Kind)?\b | \bStartActivity\s*\( | \bStartSpan\b
      | \bstart_as_current_span\b | \b[Tt]racer\b | \bspan\.(?:set|add|record|end)\w*
      | \bMeter\b | \bCreate(?:Histogram|Counter|UpDownCounter|ObservableGauge)\b
      | \bStopwatch\b | \bCfsTrace\w* | (?i:\bopentelemetry\b) | @WithSpan\b | @Timed\b
      | (?i:traceparent|tracestate|correlation[-_]?id|x-request-id) | \bbaggage\b
    """),
]
FAMILIES = [(name, re.compile(rx, re.VERBOSE)) for name, rx in FAMILIES]
LOGGING = dict(FAMILIES)["logging"]

# A secret-looking name. The lookbehinds drop the tokens that are not credentials.
SECRET_WORD = re.compile(r"""(?ix)
    (?<!cancellation)(?<!cancel)(?<!stopping)(?<!continuation)(?<!next)(?<!page)token
  | secret | passw(?:or)?d | credential | api[_-]?key | app[_-]?key | access[_-]?key
  | private[_-]?key | authorization | bearer | connection[_-]?string | presigned
  | cookie
""")
# Whole payloads: the usual way a secret reaches a log without being named.
PAYLOAD = re.compile(r"""(?x)
    \bJsonSerializer\.Serialize | \bSerializeObject\b | \.ToJson\b | \bJSON\.stringify
  | \bjson\.dumps | \{@\w+ | \.Headers\b | (?i:\b(?:request|response)?body\b|\bpayload\b)
""")
# Statements that write to a terminal, a CI log or a CI variable file.
SHELL_OUTPUT = re.compile(r"""(?x)
    \becho\b | \bprintf\b | \bcat\b | \btee\b | >> | ::set-output | ::debug::
  | ::notice:: | ::warning:: | ::error:: | \bGITHUB_(?:OUTPUT|ENV|STEP_SUMMARY)\b
  | \bWrite-(?:Host|Output|Verbose|Debug|Information)\b
""")
SHELL_TRACE = re.compile(r"\bset\s+-[A-Za-z]*x[A-Za-z]*\b|\bset\s+-o\s+xtrace\b|\bSet-PSDebug\b")
COMMENT = re.compile(r"^\s*(?://|/\*|\*/|\*\s|\*$|\#(?!!)|--\s|<!--)")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")


class GitError(Exception):
    pass


def git(*args, check=True):
    """Run a read-only git command and return (returncode, stdout)."""
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=off", *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise GitError("could not run git: %s" % exc)
    if check and proc.returncode != 0:
        raise GitError(proc.stderr.decode("utf-8", "replace").strip() or "git failed")
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


def default_base():
    """The default branch as a ref this clone knows, or None."""
    _, head = git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False)
    for ref in [head.strip(), "origin/main", "origin/master", "main", "master"]:
        if ref and git("rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)[0] == 0:
            return ref
    return None


def resolve_range(args):
    """Return (git diff arguments, human label) for the requested mode."""
    if args.staged:
        return ["--cached"], "staged changes"
    if args.worktree:
        return ["HEAD"], "uncommitted changes"
    if args.range:
        return [args.range], args.range
    base = args.base or default_base()
    if not base:
        raise GitError("no default branch found; pass --base, --range, --staged or --worktree")
    spec = "%s...HEAD" % base  # three dots: changes since the merge-base
    return [spec], spec


def glob_to_regex(glob):
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE)


def load_repo_scope(root):
    """Scope lines from the ```telemetry-scope block of <root>/.telemetry-rules.md."""
    try:
        with open(os.path.join(root, ".telemetry-rules.md"), encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return []
    block = re.search(r"^```telemetry-scope[ \t]*\r?\n(.*?)^```", text, re.S | re.M)
    rules = []
    for line in (block.group(1).splitlines() if block else []):
        parts = line.split("#", 1)[0].split(None, 1)
        if len(parts) == 2 and parts[0] in TREATMENTS:
            rules.append((parts[0], parts[1].strip()))
    return rules


def make_classifier(repo_rules):
    compiled = [(t, glob_to_regex(g)) for t, g in list(repo_rules) + DEFAULT_SCOPE]

    def classify(path):
        for treatment, pattern in compiled:
            if pattern.match(path):
                return treatment
        return "full" if os.path.splitext(path)[1].lower() in CODE_EXTENSIONS else "skip"

    return classify


def unquote(path):
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        path = path[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return path


def added_lines(patch):
    """Yield (path, new line number, text) for each added line of a -U0 patch."""
    path, line_no, in_hunk = None, 0, False
    for raw in patch.split("\n"):
        if raw.startswith("diff --git "):
            path, in_hunk = None, False
        elif not in_hunk and raw.startswith("+++ "):
            target = unquote(raw[4:].rstrip("\r\t"))
            path = None if target == "/dev/null" else target[2:]  # drop "b/"
        elif raw.startswith("@@"):
            match = HUNK.match(raw)
            line_no, in_hunk = (int(match.group(1)) if match else 0), True
        elif in_hunk and raw.startswith("+") and path:
            yield path, line_no, raw[1:].rstrip("\r")
            line_no += 1


def scan_line(text, treatment):
    """Return (families, sensitive keyword or None) for one added line."""
    if COMMENT.match(text):
        return [], None
    secret = SECRET_WORD.search(text)
    if treatment == "secrets-only":
        if SHELL_TRACE.search(text):
            return ["sensitive"], "shell tracing"
        if secret and SHELL_OUTPUT.search(text):
            return ["sensitive"], secret.group(0).strip()
        return [], None
    families = [name for name, pattern in FAMILIES if pattern.search(text)]
    if LOGGING.search(text):
        payload = PAYLOAD.search(text)
        if secret or payload:
            keyword = secret.group(0) if secret else payload.group(0)
            return families + ["sensitive"], keyword.strip()
    return families, None


def collect(patch, classify):
    """Map path -> {treatment, families: {name: count}, hits: [...]} for relevant files."""
    files = {}
    for path, line_no, text in added_lines(patch):
        treatment = classify(path)
        if treatment == "skip":
            continue
        families, keyword = scan_line(text, treatment)
        if not families:
            continue
        entry = files.setdefault(path, {"treatment": treatment, "families": {}, "hits": []})
        for name in families:
            entry["families"][name] = entry["families"].get(name, 0) + 1
        shown = text.strip()
        if keyword is not None:  # never echo a line that may hold a secret
            shown = '(content hidden; matched "%s")' % keyword
        elif len(shown) > MAX_TEXT:
            shown = shown[: MAX_TEXT - 3] + "..."
        entry["hits"].append({"line": line_no, "families": families, "text": shown})
    return files


def render_text(label, counts, files, max_lines):
    out = ["telemetry-prefilter: %s" % label]
    out.append(
        "%d files changed: %d in full scope, %d secrets-only, %d skipped. "
        "%d touch telemetry-relevant constructs."
        % (counts["changed"], counts["full"], counts["secrets-only"], counts["skip"], len(files))
    )
    for path in sorted(files):
        entry = files[path]
        summary = ", ".join("%s %d" % item for item in sorted(entry["families"].items()))
        out.append("")
        out.append("%s  (%s)  %s" % (path, entry["treatment"], summary))
        hits = entry["hits"] if max_lines == 0 else entry["hits"][:max_lines]
        for hit in hits:
            out.append("  %5d  %-22s %s" % (hit["line"], ",".join(hit["families"]), hit["text"]))
        if len(hits) < len(entry["hits"]):
            out.append("         ... %d more lines" % (len(entry["hits"]) - len(hits)))
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Report whether a git diff touches telemetry-relevant constructs.",
        epilog="Exit codes: 0 nothing relevant (or relevant without --exit-code), "
               "10 relevant with --exit-code, 2 usage or git error.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="scan what is staged for commit")
    mode.add_argument("--worktree", action="store_true", help="scan uncommitted changes vs HEAD")
    mode.add_argument("--base", metavar="REF", help="scan this branch against REF (merge-base)")
    mode.add_argument("--range", metavar="A..B", help="scan an explicit revision range")
    parser.add_argument("--exit-code", action="store_true", help="exit 10 when something relevant is found")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--max-lines", type=int, default=20, metavar="N", help="lines listed per file; 0 lists all")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        root = git("rev-parse", "--show-toplevel")[1].strip()
        spec, label = resolve_range(args)
        common = ["--no-color", "--no-ext-diff", "--diff-filter=ACMR", "-M"]
        names = git("diff", "--name-only", "-z", *common, *spec)[1]
        patch = git("diff", "-U0", *common, *spec)[1]
    except GitError as exc:
        print("telemetry-prefilter: %s" % exc, file=sys.stderr)
        return EXIT_ERROR

    classify = make_classifier(load_repo_scope(root))
    counts = {"changed": 0, "full": 0, "secrets-only": 0, "skip": 0}
    for name in filter(None, names.split("\0")):
        counts["changed"] += 1
        counts[classify(name)] += 1
    files = collect(patch, classify)

    if not files:
        print(
            "telemetry-prefilter: nothing telemetry-relevant in %s (%d files changed)"
            % (label, counts["changed"]),
            file=sys.stderr,
        )
        if args.format == "json":
            print(json.dumps({"range": label, "counts": counts, "relevant": []}))
        return 0

    if args.format == "json":
        relevant = [dict(path=path, **files[path]) for path in sorted(files)]
        print(json.dumps({"range": label, "counts": counts, "relevant": relevant}, indent=2))
    else:
        print(render_text(label, counts, files, max(args.max_lines, 0)))
    return EXIT_RELEVANT if args.exit_code else 0


if __name__ == "__main__":
    sys.exit(main())
