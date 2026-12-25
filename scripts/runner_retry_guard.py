'''识别因托管 runner 未分配、失联或 Artifact 创建超时导致的 CI 基础设施故障，并在独立 guardian 中触发重试。'''

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request


ACQUISITION_MARKER = 'not acquired by runner of type hosted'
ACQUISITION_ATTEMPTS_MARKER = 'after multiple attempts'
RUNNER_LOST_COMMUNICATION_MARKER = 'the hosted runner lost communication with the server'
CONCURRENCY_CANCEL_MARKER = 'canceling since a higher priority waiting request'
MANUAL_CANCEL_MARKER = 'the run was canceled by'
TIMEOUT_CANCEL_MARKER = 'has exceeded the maximum execution time'
ARTIFACT_CREATE_FAILURE_MARKER = 'failed to createartifact'
ARTIFACT_CREATE_TIMEOUT_MARKERS = ('unable to make request', 'etimedout')
RETRYABLE_EVENTS = ('push', 'pull_request', 'merge_group')
RETRYABLE_RUN_CONCLUSIONS = ('failure', 'cancelled')
DEFAULT_MAX_ATTEMPTS = 10
DEFAULT_JOB_INCLUDE_PATTERN = '.*'
DEFAULT_JOB_EXCLUDE_PATTERN = ''
JOB_PAGE_SIZE = 100
MERGE_GROUP_BRANCH_RE = re.compile(r'^gh-readonly-queue/.+/pr-(?P<number>\d+)-[0-9a-fA-F]+$')
MERGE_QUEUE_FAILED_CHECKS = 'failed_checks'
MERGE_QUEUE_QUERY = '''query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      id
      number
      state
      headRefOid
      mergeQueueEntry { id state position }
      commits(last: 1) {
        nodes {
          commit { oid committedDate }
        }
      }
      timelineItems(last: 100, itemTypes: [
        REMOVED_FROM_MERGE_QUEUE_EVENT,
        ADDED_TO_MERGE_QUEUE_EVENT
      ]) {
        nodes {
          __typename
          ... on RemovedFromMergeQueueEvent {
            createdAt
            reason
            beforeCommit { oid }
            actor { login }
          }
          ... on AddedToMergeQueueEvent {
            createdAt
            actor { login }
          }
        }
      }
    }
  }
}'''
ENQUEUE_PULL_REQUEST_MUTATION = '''mutation($pullRequestId: ID!, $expectedHeadOid: GitObjectID) {
  enqueuePullRequest(input: {
    pullRequestId: $pullRequestId,
    expectedHeadOid: $expectedHeadOid
  }) {
    mergeQueueEntry { id state position }
  }
}'''

KIND_LABELS = {
    'acquisition_cancel': 'runner 未分配取消',
    'runner_lost_communication': 'runner 失联',
    'artifact_upload_timeout': 'Artifact 创建超时',
    'concurrency_cancel': '并发取消',
    'manual_cancel': '手动取消',
    'timeout': '执行超时',
    'failure': '真实失败',
    'cancelled_other': '其他取消',
    'pending': '尚未完成',
}
RETRYABLE_INFRA_KINDS = ('acquisition_cancel', 'runner_lost_communication', 'artifact_upload_timeout')


class GitHubApiError(Exception):
    def __init__(self, status, message, url=''):
        super().__init__(message)
        self.status = status
        self.message = message
        self.url = url

    def __str__(self):
        return 'GitHub API %s: %s' % (self.status, self.message)


class GitHubClient:
    '''最小 REST/GraphQL 客户端；只访问 Actions、Checks、Contents 与合并队列所需接口。'''

    def __init__(self, api_url, token, graphql_url=None):
        self.api_url = (api_url or 'https://api.github.com').rstrip('/')
        self.token = token or ''
        if graphql_url:
            self.graphql_url = graphql_url
        elif self.api_url.endswith('/api/v3'):
            self.graphql_url = self.api_url[:-len('/api/v3')] + '/api/graphql'
        else:
            self.graphql_url = 'https://api.github.com/graphql'

    def _request(self, method, path, payload=None, allow_not_found=False):
        url = path if path.startswith(('http://', 'https://')) else self.api_url + path
        headers = {
            'Accept': 'application/vnd.github+json',
            'User-Agent': 'OlivOS-Team-ci-retry',
            'X-GitHub-Api-Version': '2022-11-28',
        }
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        data = None
        if payload is not None:
            data = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read().decode('utf-8')
                return response.status, json.loads(body) if body.strip() else None
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='replace')
            message = body
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    message = parsed.get('message') or body
            except ValueError:
                pass
            if allow_not_found and exc.code == 404:
                return exc.code, None
            raise GitHubApiError(exc.code, str(message), url)

    def get_run(self, repo, run_id):
        _, data = self._request('GET', '/repos/%s/actions/runs/%s' % (repo, run_id))
        return data

    def get_jobs(self, repo, run_id, attempt):
        jobs = []
        page = 1
        while True:
            path = '/repos/%s/actions/runs/%s/attempts/%s/jobs?per_page=%d&page=%d' % (
                repo,
                run_id,
                attempt,
                JOB_PAGE_SIZE,
                page,
            )
            _, data = self._request('GET', path)
            batch = (data or {}).get('jobs') or []
            jobs.extend(batch)
            if len(batch) < JOB_PAGE_SIZE:
                break
            page += 1
        return jobs

    def get_annotations(self, job):
        url = job.get('check_run_url')
        if not url:
            return []
        _, data = self._request('GET', str(url).rstrip('/') + '/annotations')
        return data or []

    def get_commit_pulls(self, repo, sha):
        _, data = self._request('GET', '/repos/%s/commits/%s/pulls?per_page=100' % (repo, sha))
        return data or []

    def get_pull_requests_for_head(self, repo, head_owner, head_branch):
        query = urllib.parse.urlencode({
            'state': 'open',
            'head': '%s:%s' % (head_owner, head_branch),
            'per_page': 100,
        })
        _, data = self._request('GET', '/repos/%s/pulls?%s' % (repo, query))
        return data or []

    def get_ref(self, repo, ref):
        encoded = urllib.parse.quote(ref, safe='/')
        status, data = self._request('GET', '/repos/%s/git/ref/%s' % (repo, encoded), allow_not_found=True)
        return data if status != 404 else None

    def get_tag(self, repo, sha):
        status, data = self._request('GET', '/repos/%s/git/tags/%s' % (repo, sha), allow_not_found=True)
        return data if status != 404 else None

    def rerun_job(self, repo, job_id):
        self._request('POST', '/repos/%s/actions/jobs/%s/rerun' % (repo, job_id), payload={})

    def rerun_failed_jobs(self, repo, run_id):
        self._request('POST', '/repos/%s/actions/runs/%s/rerun-failed-jobs' % (repo, run_id), payload={})

    def graphql(self, query, variables=None, token=None):
        headers = {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'User-Agent': 'OlivOS-Team-ci-retry',
        }
        auth_token = token if token is not None else self.token
        if auth_token:
            headers['Authorization'] = 'Bearer ' + auth_token
        payload = json.dumps({'query': query, 'variables': variables or {}}).encode('utf-8')
        request = urllib.request.Request(self.graphql_url, data=payload, headers=headers, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read().decode('utf-8')
        except urllib.error.HTTPError as exc:
            body = exc.read().decode('utf-8', errors='replace')
            raise GitHubApiError(exc.code, body, self.graphql_url)
        data = json.loads(body) if body.strip() else {}
        errors = data.get('errors') or []
        if errors:
            messages = [str(error.get('message') or error) for error in errors if isinstance(error, dict)]
            if not messages:
                messages = [str(error) for error in errors]
            raise GitHubApiError(200, 'GraphQL error: ' + '; '.join(messages), self.graphql_url)
        return data.get('data') or {}

    def get_merge_queue_info(self, repo, pull_number):
        owner, name = repo.split('/', 1)
        data = self.graphql(
            MERGE_QUEUE_QUERY,
            {'owner': owner, 'name': name, 'number': int(pull_number)},
        )
        repository = data.get('repository') or {}
        return repository.get('pullRequest')

    def get_runs_for_head_sha(self, repo, head_sha):
        path = '/repos/%s/actions/runs?head_sha=%s&per_page=100' % (
            repo,
            urllib.parse.quote(str(head_sha), safe=''),
        )
        _, data = self._request('GET', path)
        return (data or {}).get('workflow_runs') or []

    def enqueue_pull_request(self, pull_request_id, expected_head_oid, token):
        data = self.graphql(
            ENQUEUE_PULL_REQUEST_MUTATION,
            {'pullRequestId': pull_request_id, 'expectedHeadOid': expected_head_oid},
            token=token,
        )
        return (data.get('enqueuePullRequest') or {}).get('mergeQueueEntry')


def _split_patterns(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        entries = [str(item) for item in value]
    else:
        entries = str(value).splitlines()
    return [line.strip() for line in entries if line.strip()]


def compile_job_filter(include_pattern=DEFAULT_JOB_INCLUDE_PATTERN,
                       exclude_pattern=DEFAULT_JOB_EXCLUDE_PATTERN):
    '''按 job 显示名称筛选参与判断的 job；include 与 exclude 均按行配置正则。'''
    include_lines = _split_patterns(include_pattern) or [DEFAULT_JOB_INCLUDE_PATTERN]
    exclude_lines = _split_patterns(exclude_pattern)
    includes = [re.compile(pattern) for pattern in include_lines]
    excludes = [re.compile(pattern) for pattern in exclude_lines]

    def matches(name):
        if not isinstance(name, str):
            return False
        if not any(rule.search(name) for rule in includes):
            return False
        if any(rule.search(name) for rule in excludes):
            return False
        return True

    return matches


def normalize_retryable_events(value):
    if value is None:
        return RETRYABLE_EVENTS
    if isinstance(value, str):
        entries = [item.strip() for item in value.replace('\n', ',').split(',') if item.strip()]
    else:
        entries = [str(item).strip() for item in value if str(item).strip()]
    return tuple(entries) or RETRYABLE_EVENTS


def parse_bool(value):
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _annotation_messages(annotations):
    messages = []
    for annotation in annotations or []:
        if not isinstance(annotation, dict):
            continue
        message = annotation.get('message')
        if message:
            messages.append(str(message).lower())
    return messages


def matches_acquisition_failure(job, normalized_messages):
    if job.get('runner_id') != 0:
        return False
    if job.get('runner_name'):
        return False
    if job.get('steps'):
        return False
    return any(
        ACQUISITION_MARKER in message and ACQUISITION_ATTEMPTS_MARKER in message
        for message in normalized_messages
    )


def matches_artifact_upload_timeout(job, normalized_messages):
    if job.get('conclusion') != 'failure':
        return False
    return any(
        ARTIFACT_CREATE_FAILURE_MARKER in message
        and any(marker in message for marker in ARTIFACT_CREATE_TIMEOUT_MARKERS)
        for message in normalized_messages
    )


def classify_failed_job(job, annotations):
    messages = _annotation_messages(annotations)
    if matches_acquisition_failure(job, messages):
        return 'acquisition_cancel'
    if any(RUNNER_LOST_COMMUNICATION_MARKER in message for message in messages):
        return 'runner_lost_communication'
    if matches_artifact_upload_timeout(job, messages):
        return 'artifact_upload_timeout'
    if any(CONCURRENCY_CANCEL_MARKER in message for message in messages):
        return 'concurrency_cancel'
    if any(MANUAL_CANCEL_MARKER in message for message in messages):
        return 'manual_cancel'
    if any(TIMEOUT_CANCEL_MARKER in message for message in messages):
        return 'timeout'
    if job.get('conclusion') == 'failure':
        return 'failure'
    if job.get('conclusion') == 'cancelled':
        return 'cancelled_other'
    return str(job.get('conclusion') or 'other')


def build_decision(jobs, annotations_provider,
                   include_pattern=DEFAULT_JOB_INCLUDE_PATTERN,
                   exclude_pattern=DEFAULT_JOB_EXCLUDE_PATTERN):
    matcher = compile_job_filter(include_pattern, exclude_pattern)
    entries = []
    candidates = []
    blockers = []
    pending = []
    ok_count = 0
    for job in jobs or []:
        name = job.get('name') or ''
        if not matcher(name):
            continue
        status = job.get('status')
        conclusion = job.get('conclusion') or ''
        if status != 'completed':
            kind = 'pending'
        elif conclusion in ('success', 'skipped', 'neutral'):
            ok_count += 1
            continue
        else:
            annotations = annotations_provider(job)
            kind = classify_failed_job(job, annotations)
        entry = {
            'id': job.get('id'),
            'name': name,
            'conclusion': conclusion,
            'kind': kind,
        }
        entries.append(entry)
        if kind == 'pending':
            pending.append(entry)
        elif kind in RETRYABLE_INFRA_KINDS:
            candidates.append(entry)
        else:
            blockers.append(entry)

    if pending:
        retryable = False
        reason = '存在尚未完成的匹配 job，暂不能判断'
    elif blockers:
        retryable = False
        reason = '存在非 runner 未分配取消、runner 失联或 Artifact 创建超时的失败或取消 job'
    elif candidates:
        retryable = True
        reason = '所有失败/取消的匹配 job 均为 runner 未分配取消、runner 失联或 Artifact 创建超时'
    else:
        retryable = False
        reason = '没有失败或取消的匹配 job'
    return {
        'include_pattern': include_pattern,
        'exclude_pattern': exclude_pattern,
        'retryable': retryable,
        'reason': reason,
        'entries': entries,
        'candidates': candidates,
        'blockers': blockers,
        'pending': pending,
        'ok_count': ok_count,
    }


def _table_cell(value):
    text = ' '.join(str(value or '').split()).replace('|', '\\|')
    if len(text) > 160:
        text = text[:159] + '…'
    return text or '-'


def render_decision_summary(decision, heading):
    lines = [
        '### ' + heading,
        '',
        '- 判定：%s' % ('**可自动重试**' if decision.get('retryable') else '不自动重试'),
        '- 原因：%s' % decision.get('reason'),
    ]
    include_pattern = decision.get('include_pattern') or DEFAULT_JOB_INCLUDE_PATTERN
    exclude_pattern = decision.get('exclude_pattern') or ''
    lines.append('- Job 包含规则：`%s`' % include_pattern)
    if exclude_pattern:
        lines.append('- Job 排除规则：`%s`' % exclude_pattern)
    entries = decision.get('entries') or []
    if entries:
        lines.extend([
            '',
            '| Job | 结论 | 分类 |',
            '| --- | --- | --- |',
        ])
        for entry in entries:
            label = KIND_LABELS.get(entry.get('kind'), entry.get('kind'))
            lines.append(
                '| `%s` | %s | %s |' % (
                    _table_cell(entry.get('name')),
                    _table_cell(entry.get('conclusion')),
                    _table_cell(label),
                )
            )
    return '\n'.join(lines) + '\n'


def append_step_summary(text):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not path:
        return
    try:
        with open(path, 'a', encoding='utf-8') as summary_file:
            summary_file.write(text)
    except OSError:
        pass


def _write_outputs(retryable, reason, action='none'):
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    try:
        with open(path, 'a', encoding='utf-8') as output_file:
            flag = 'true' if retryable else 'false'
            output_file.write('retryable=%s\n' % flag)
            output_file.write('action=%s\n' % str(action or 'none').replace('\n', ' '))
            output_file.write('reason=%s\n' % str(reason or '').replace('\n', ' '))
    except OSError:
        pass


def observe_run(api, repo, run_id, run_attempt,
                include_pattern=DEFAULT_JOB_INCLUDE_PATTERN,
                exclude_pattern=DEFAULT_JOB_EXCLUDE_PATTERN):
    jobs = api.get_jobs(repo, run_id, run_attempt)
    decision = build_decision(jobs, api.get_annotations, include_pattern, exclude_pattern)
    summary = render_decision_summary(decision, 'Runner 未分配取消判断')
    print(summary)
    append_step_summary('\n' + summary)
    _write_outputs(decision.get('retryable'), decision.get('reason'), 'none')
    return decision


def check_run_freshness(api, repo, run):
    event = run.get('event')
    head_sha = run.get('head_sha') or ''
    if event == 'pull_request':
        head_repository = run.get('head_repository') or {}
        head_owner = ((head_repository.get('owner') or {}).get('login')) or ''
        head_branch = run.get('head_branch') or ''
        if head_owner and head_branch:
            pulls = api.get_pull_requests_for_head(repo, head_owner, head_branch)
        else:
            pulls = api.get_commit_pulls(repo, head_sha)
        if not any(
            pr.get('state') == 'open' and ((pr.get('head') or {}).get('sha') == head_sha)
            for pr in pulls or []
        ):
            return False, 'PR 已关闭或 head 已更新'
        return True, ''
    if event == 'push':
        branch = run.get('head_branch') or ''
        if not branch:
            return False, 'push run 缺少 head_branch'
        ref = api.get_ref(repo, 'heads/' + branch)
        if ref is not None:
            ref_sha = (ref.get('object') or {}).get('sha')
            if ref_sha != head_sha:
                return False, '分支已前进到其他提交'
            return True, ''
        ref = api.get_ref(repo, 'tags/' + branch)
        if ref is None:
            return False, '分支或标签引用已不存在'
        target = ref.get('object') or {}
        ref_sha = target.get('sha')
        if target.get('type') == 'tag':
            tag = api.get_tag(repo, ref_sha) or {}
            ref_sha = (tag.get('object') or {}).get('sha')
        elif target.get('type') != 'commit':
            return False, '无法解析标签引用的提交'
        if ref_sha != head_sha:
            return False, '标签已指向其他提交'
        return True, ''
    return False, '事件 %s 不在自动重试范围内' % event


def parse_merge_group_pr_number(head_branch):
    if not isinstance(head_branch, str):
        return None
    match = MERGE_GROUP_BRANCH_RE.match(head_branch)
    if not match:
        return None
    return int(match.group('number'))


def inspect_merge_queue_removal(info, run, max_attempts, enqueue_token):
    if not info:
        return False, '无法读取 PR 的合并队列信息', None
    if info.get('state') != 'OPEN':
        return False, 'PR 不是 OPEN 状态（state=%s）' % info.get('state'), None
    if info.get('mergeQueueEntry'):
        return False, 'PR 已在合并队列中，无需自动重入队', None
    head_oid = info.get('headRefOid') or ''
    if not head_oid:
        return False, 'PR 缺少 headRefOid', None
    head_nodes = ((info.get('commits') or {}).get('nodes') or [])
    head_commit = ((head_nodes[0] or {}).get('commit') or {}) if head_nodes else {}
    head_date = head_commit.get('committedDate') or ''
    if not head_date:
        return False, '无法读取 PR head 提交时间，跳过自动重入队', None
    nodes = ((info.get('timelineItems') or {}).get('nodes') or [])
    run_sha = run.get('head_sha') or ''
    matching = []
    for index, node in enumerate(nodes):
        if node.get('__typename') != 'RemovedFromMergeQueueEvent':
            continue
        before_commit = node.get('beforeCommit') or {}
        if run_sha and before_commit.get('oid') == run_sha:
            matching.append((index, node))
    if not matching:
        return False, '未找到当前 merge group 的移出记录', None
    removal_index, removal = matching[-1]
    reason = removal.get('reason')
    if reason != MERGE_QUEUE_FAILED_CHECKS:
        return False, '合并队列移出原因不是 %s（reason=%s）' % (MERGE_QUEUE_FAILED_CHECKS, reason), None
    if any(
        node.get('__typename') == 'AddedToMergeQueueEvent'
        for node in nodes[removal_index + 1:]
    ):
        return False, 'PR 在移出后已被重新加入合并队列', None
    removal_created_at = removal.get('createdAt') or ''
    if removal_created_at and head_date > removal_created_at:
        return False, 'PR head 在移出后已更新', None
    failed_count = 0
    for index, node in enumerate(nodes):
        if node.get('__typename') != 'RemovedFromMergeQueueEvent':
            continue
        if node.get('reason') != MERGE_QUEUE_FAILED_CHECKS:
            continue
        if index == removal_index or (node.get('createdAt') or '') >= head_date:
            failed_count += 1
    if failed_count >= max(1, int(max_attempts)):
        return False, '当前 head 的 failed_checks 移出次数已达上限（%s/%s）' % (
            failed_count,
            max_attempts,
        ), None
    if not enqueue_token:
        return False, '缺少 GitHub App token 凭据，跳过自动重入队', None
    return True, '合并队列移出原因为 failed_checks', {
        'id': info.get('id'),
        'number': info.get('number'),
        'head_oid': head_oid,
        'failed_checks_count': failed_count,
        'removal_created_at': removal_created_at,
    }


def plan_retry(api, repo, run_id, max_attempts=DEFAULT_MAX_ATTEMPTS, enqueue_token='',
               job_include_pattern=DEFAULT_JOB_INCLUDE_PATTERN,
               job_exclude_pattern=DEFAULT_JOB_EXCLUDE_PATTERN,
               retryable_events=RETRYABLE_EVENTS):
    run = api.get_run(repo, run_id)
    attempt = int(run.get('run_attempt') or 1)
    planned = {
        'should_retry': False,
        'reason': '',
        'run_id': run_id,
        'run_attempt': attempt,
        'decision': None,
        'candidates': [],
        'action': 'none',
    }
    if run.get('conclusion') not in RETRYABLE_RUN_CONCLUSIONS:
        planned['reason'] = '源 run 结论不是 failure 或 cancelled'
        return planned
    event = run.get('event')
    allowed_events = normalize_retryable_events(retryable_events)
    if event not in allowed_events:
        planned['reason'] = '事件 %s 不在自动重试范围内' % event
        return planned
    if attempt >= max(1, int(max_attempts)):
        planned['reason'] = '已达到最大自动重试次数（run_attempt=%s）' % attempt
        return planned
    merge_queue_context = None
    if event == 'merge_group':
        pull_number = parse_merge_group_pr_number(run.get('head_branch'))
        if pull_number is None:
            planned['reason'] = '无法从 merge_group 分支解析 PR 编号'
            return planned
        info = api.get_merge_queue_info(repo, pull_number)
        allowed, queue_reason, merge_queue_context = inspect_merge_queue_removal(
            info,
            run,
            max_attempts,
            enqueue_token,
        )
        if not allowed:
            planned['reason'] = queue_reason
            return planned
    else:
        fresh, fresh_reason = check_run_freshness(api, repo, run)
        if not fresh:
            planned['reason'] = fresh_reason
            return planned
    jobs = api.get_jobs(repo, run_id, attempt)
    decision = build_decision(jobs, api.get_annotations, job_include_pattern, job_exclude_pattern)
    planned['decision'] = decision
    planned['candidates'] = decision.get('candidates') or []
    if not decision.get('retryable'):
        planned['reason'] = decision.get('reason') or '不满足自动重试条件'
        return planned
    planned['should_retry'] = True
    planned['reason'] = decision.get('reason') or ''
    if event == 'merge_group':
        planned['action'] = 'enqueue_merge_queue'
        planned['pull_request'] = merge_queue_context
    else:
        planned['action'] = 'rerun'
    return planned


def execute_plan(api, repo, plan, enqueue_token='', dry_run=False):
    if not plan.get('should_retry'):
        return {
            'performed': False,
            'reason': plan.get('reason') or '不满足自动重试条件',
            'candidates': [],
        }
    candidates = plan.get('candidates') or []
    if not candidates:
        return {'performed': False, 'reason': '没有可重试的候选 job', 'candidates': []}
    if plan.get('action') == 'enqueue_merge_queue':
        if not enqueue_token:
            return {
                'performed': False,
                'reason': '缺少 GitHub App token 凭据，跳过自动重入队',
                'candidates': candidates,
            }
        pull_request = plan.get('pull_request') or {}
        if dry_run:
            return {
                'performed': False,
                'dry_run': True,
                'method': 'merge_queue_enqueue',
                'reason': 'dry-run：将把 PR 重新加入合并队列',
                'candidates': candidates,
                'pull_request': pull_request,
            }
        try:
            entry = api.enqueue_pull_request(
                pull_request.get('id'),
                pull_request.get('head_oid'),
                enqueue_token,
            )
        except GitHubApiError:
            info = api.get_merge_queue_info(repo, pull_request.get('number'))
            if info and info.get('mergeQueueEntry'):
                return {
                    'performed': True,
                    'method': 'merge_queue_enqueue',
                    'reason': 'PR 已在合并队列中（并发入队），视为重入队成功',
                    'candidates': candidates,
                    'pull_request': pull_request,
                    'merge_queue_entry': info.get('mergeQueueEntry'),
                }
            raise
        return {
            'performed': True,
            'method': 'merge_queue_enqueue',
            'reason': '通过 GitHub App token 将 PR 重新加入合并队列',
            'candidates': candidates,
            'pull_request': pull_request,
            'merge_queue_entry': entry,
        }
    if dry_run:
        return {
            'performed': False,
            'dry_run': True,
            'method': 'job' if len(candidates) == 1 else 'failed_jobs',
            'reason': 'dry-run：将重试基础设施瞬态故障的 job 及其依赖',
            'candidates': candidates,
        }
    try:
        if len(candidates) == 1:
            job_id = candidates[0].get('id')
            api.rerun_job(repo, job_id)
            return {
                'performed': True,
                'method': 'job',
                'job_id': job_id,
                'reason': '通过 job rerun 重试基础设施瞬态故障的 job 及其依赖',
                'candidates': candidates,
            }
        api.rerun_failed_jobs(repo, plan['run_id'])
        return {
            'performed': True,
            'method': 'failed_jobs',
            'reason': '通过 rerun-failed-jobs 重试基础设施瞬态故障的 job 及其依赖',
            'candidates': candidates,
        }
    except GitHubApiError as exc:
        if exc.status == 403 and 'already running' in str(exc).lower():
            return {
                'performed': False,
                'reason': 'workflow 已在运行，跳过并发重试：%s' % exc.message,
                'candidates': candidates,
            }
        raise


def _run_url(repo, run_id):
    server_url = (os.environ.get('GITHUB_SERVER_URL') or 'https://github.com').rstrip('/')
    return '%s/%s/actions/runs/%s' % (server_url, repo, run_id)


def execute_guardian(api, repo, run_id, max_attempts, enqueue_token='',
                     job_include_pattern=DEFAULT_JOB_INCLUDE_PATTERN,
                     job_exclude_pattern=DEFAULT_JOB_EXCLUDE_PATTERN,
                     retryable_events=RETRYABLE_EVENTS,
                     dry_run=False,
                     plan=None):
    if plan is None:
        plan = plan_retry(
            api,
            repo,
            run_id,
            max_attempts,
            enqueue_token,
            job_include_pattern=job_include_pattern,
            job_exclude_pattern=job_exclude_pattern,
            retryable_events=retryable_events,
        )
    result = execute_plan(api, repo, plan, enqueue_token, dry_run=dry_run)
    lines = [
        '### Runner 基础设施故障自动重试',
        '',
        '- 源 run：[`%s`](%s)（attempt %s）' % (
            run_id,
            _run_url(repo, run_id),
            plan.get('run_attempt'),
        ),
    ]
    if result.get('performed'):
        lines.append('- 动作：已触发重试（%s）' % result.get('method'))
        lines.append('- 原因：%s' % result.get('reason'))
        if result.get('method') == 'merge_queue_enqueue':
            pull_request = result.get('pull_request') or {}
            lines.append(
                '- 目标 PR：`#%s`（failed_checks 次数 %s）' % (
                    pull_request.get('number'),
                    pull_request.get('failed_checks_count'),
                )
            )
        for entry in result.get('candidates') or []:
            lines.append('- 目标 job：`%s`（%s）' % (entry.get('name'), entry.get('id')))
    elif result.get('dry_run'):
        lines.append('- 动作：dry-run，未执行重试')
        lines.append('- 计划动作：%s' % result.get('method'))
        lines.append('- 原因：%s' % result.get('reason'))
        if result.get('candidates'):
            for entry in result.get('candidates') or []:
                lines.append('- 目标 job：`%s`（%s）' % (entry.get('name'), entry.get('id')))
    else:
        lines.append('- 动作：未执行重试')
        lines.append('- 原因：%s' % result.get('reason'))
    summary = '\n'.join(lines) + '\n'
    print(summary)
    append_step_summary('\n' + summary)
    planned_action = plan.get('action') if plan.get('should_retry') else 'none'
    _write_outputs(
        plan.get('should_retry'),
        result.get('reason') or plan.get('reason'),
        planned_action,
    )
    return plan, result


def load_github_event(path=None):
    event_path = path or os.environ.get('GITHUB_EVENT_PATH') or ''
    if not event_path:
        return {}
    try:
        with open(event_path, 'r', encoding='utf-8') as event_file:
            event = json.load(event_file)
    except (OSError, ValueError):
        return {}
    return event if isinstance(event, dict) else {}


def find_merge_group_failed_runs(api, repo, event):
    merge_group = event.get('merge_group') if isinstance(event, dict) else None
    if not isinstance(merge_group, dict):
        return [], 'merge_group 事件缺少 merge_group 对象'
    head_sha = str(merge_group.get('head_sha') or '')
    head_ref = str(merge_group.get('head_ref') or '')
    head_ref_name = head_ref[len('refs/heads/'):] if head_ref.startswith('refs/heads/') else head_ref
    if not head_sha or parse_merge_group_pr_number(head_ref_name) is None:
        return [], 'merge_group 事件缺少可用的 head_sha 或 head_ref'
    try:
        runs = api.get_runs_for_head_sha(repo, head_sha)
    except GitHubApiError as exc:
        return [], '读取 merge group 源 run 失败：%s' % exc
    candidates = [
        run for run in runs or []
        if run.get('event') == 'merge_group'
        and run.get('conclusion') in RETRYABLE_RUN_CONCLUSIONS
        and (not head_ref_name or run.get('head_branch') == head_ref_name)
    ]
    if not candidates:
        return [], '未找到失败的 merge_group 源 run（head_sha=%s）' % head_sha
    candidates.sort(key=lambda run: str(run.get('created_at') or ''), reverse=True)
    return candidates, ''


def run_merge_queue_removed(api, repo, event, max_attempts,
                            enqueue_token='',
                            job_include_pattern=DEFAULT_JOB_INCLUDE_PATTERN,
                            job_exclude_pattern=DEFAULT_JOB_EXCLUDE_PATTERN,
                            dry_run=False):
    event = event if isinstance(event, dict) else {}
    if event.get('action') != 'destroyed':
        return {'skipped': True, 'reason': '事件不是 merge_group destroyed（action=%s）' % event.get('action')}
    if event.get('reason') == 'merged':
        return {'skipped': True, 'reason': '合并组 reason 为 merged，无需重新入队'}
    candidates, skip_reason = find_merge_group_failed_runs(api, repo, event)
    if not candidates:
        return {'skipped': True, 'reason': skip_reason}
    selected_run = None
    selected_plan = None
    fallback = None
    for run in candidates:
        plan = plan_retry(
            api,
            repo,
            run.get('id'),
            max_attempts,
            enqueue_token,
            job_include_pattern=job_include_pattern,
            job_exclude_pattern=job_exclude_pattern,
            retryable_events=('merge_group',),
        )
        if fallback is None:
            fallback = (run, plan)
        if plan.get('should_retry') or (plan.get('decision') or {}).get('entries'):
            selected_run, selected_plan = run, plan
            break
    if selected_run is None:
        selected_run, selected_plan = fallback
    plan, result = execute_guardian(
        api,
        repo,
        selected_run.get('id'),
        max_attempts,
        enqueue_token,
        job_include_pattern=job_include_pattern,
        job_exclude_pattern=job_exclude_pattern,
        retryable_events=('merge_group',),
        dry_run=dry_run,
        plan=selected_plan,
    )
    return {'skipped': False, 'run_id': selected_run.get('id'), 'plan': plan, 'result': result}


def _write_merge_queue_removed_skip(reason):
    summary = '\n### Merge Queue 移出后自动重入队\n\n- 动作：未执行重入队\n- 原因：%s\n' % reason
    print(summary)
    append_step_summary(summary)
    _write_outputs(False, reason, 'none')


def _add_common_arguments(parser):
    parser.add_argument('--repo', default=None)
    parser.add_argument('--token', default=None)
    parser.add_argument('--api-url', default=None)
    parser.add_argument('--graphql-url', default=None)
    parser.add_argument('--job-include-pattern', default=None)
    parser.add_argument('--job-exclude-pattern', default=None)


def main(argv=None):
    parser = argparse.ArgumentParser(description='CI runner 未分配取消/失联判断与自动重试')
    subparsers = parser.add_subparsers(dest='mode')
    observe = subparsers.add_parser('observe', help='只输出判断结果，不触发重试')
    _add_common_arguments(observe)
    observe.add_argument('--run-id', default=None)
    observe.add_argument('--run-attempt', default=None)
    execute = subparsers.add_parser('execute', help='在源 run 完成后判断并触发重试')
    _add_common_arguments(execute)
    execute.add_argument('--run-id', default=None)
    execute.add_argument('--max-attempts', type=int, default=None)
    execute.add_argument('--enqueue-token', default=None)
    execute.add_argument('--retryable-events', default=None)
    execute.add_argument('--dry-run', action='store_true')
    merge_removed = subparsers.add_parser(
        'merge_queue_removed',
        help='在 merge_group destroyed 事件后补判并重新入队',
    )
    _add_common_arguments(merge_removed)
    merge_removed.add_argument('--event-path', default=None)
    merge_removed.add_argument('--max-attempts', type=int, default=None)
    merge_removed.add_argument('--enqueue-token', default=None)
    merge_removed.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    if not args.mode:
        parser.print_help()
        return 2

    repo = args.repo or os.environ.get('GITHUB_REPOSITORY') or ''
    token = args.token or os.environ.get('GITHUB_TOKEN') or ''
    api_url = args.api_url or os.environ.get('GITHUB_API_URL') or 'https://api.github.com'
    graphql_url = args.graphql_url or os.environ.get('GITHUB_GRAPHQL_URL') or None
    api = GitHubClient(api_url, token, graphql_url)
    include_pattern = (
        args.job_include_pattern
        or os.environ.get('CI_RETRY_JOB_INCLUDE_PATTERN')
        or DEFAULT_JOB_INCLUDE_PATTERN
    )
    exclude_pattern = (
        args.job_exclude_pattern
        if args.job_exclude_pattern is not None
        else os.environ.get('CI_RETRY_JOB_EXCLUDE_PATTERN') or DEFAULT_JOB_EXCLUDE_PATTERN
    )

    if args.mode == 'observe':
        try:
            run_id = args.run_id or os.environ.get('GITHUB_RUN_ID')
            run_attempt = int(args.run_attempt or os.environ.get('GITHUB_RUN_ATTEMPT') or '1')
            if not repo or not run_id:
                raise RuntimeError('缺少 GITHUB_REPOSITORY 或 GITHUB_RUN_ID')
            observe_run(api, repo, run_id, run_attempt, include_pattern, exclude_pattern)
        except Exception as exc:
            message = 'Runner 重试判断失败：%s' % exc
            print('::warning::' + message)
            append_step_summary('\n### Runner 未分配取消判断\n\n- 判定：跳过（%s）\n' % message)
        return 0

    if args.mode == 'merge_queue_removed':
        try:
            max_attempts = args.max_attempts or int(os.environ.get('CI_RETRY_MAX_ATTEMPTS') or DEFAULT_MAX_ATTEMPTS)
            enqueue_token = args.enqueue_token or os.environ.get('CI_RETRY_ENQUEUE_TOKEN') or ''
            dry_run = args.dry_run or parse_bool(os.environ.get('CI_RETRY_DRY_RUN'))
            if not repo:
                raise RuntimeError('缺少 GITHUB_REPOSITORY')
            event = load_github_event(args.event_path)
            outcome = run_merge_queue_removed(
                api,
                repo,
                event,
                max_attempts,
                enqueue_token,
                job_include_pattern=include_pattern,
                job_exclude_pattern=exclude_pattern,
                dry_run=dry_run,
            )
            if outcome.get('skipped'):
                _write_merge_queue_removed_skip(outcome.get('reason') or '跳过自动重入队')
            return 0
        except Exception as exc:
            message = 'Merge Queue 移出后自动重入队失败：%s' % exc
            print(message, file=sys.stderr)
            append_step_summary('\n### Merge Queue 移出后自动重入队\n\n- 动作：执行失败（%s）\n' % message)
            return 1

    try:
        run_id = args.run_id or os.environ.get('SOURCE_RUN_ID')
        max_attempts = args.max_attempts or int(os.environ.get('CI_RETRY_MAX_ATTEMPTS') or DEFAULT_MAX_ATTEMPTS)
        enqueue_token = args.enqueue_token or os.environ.get('CI_RETRY_ENQUEUE_TOKEN') or ''
        retryable_events = (
            args.retryable_events
            or os.environ.get('CI_RETRY_RETRYABLE_EVENTS')
            or ','.join(RETRYABLE_EVENTS)
        )
        dry_run = args.dry_run or parse_bool(os.environ.get('CI_RETRY_DRY_RUN'))
        if not repo or not run_id:
            raise RuntimeError('缺少 GITHUB_REPOSITORY 或源 run id')
        execute_guardian(
            api,
            repo,
            run_id,
            max_attempts,
            enqueue_token,
            job_include_pattern=include_pattern,
            job_exclude_pattern=exclude_pattern,
            retryable_events=retryable_events,
            dry_run=dry_run,
        )
        return 0
    except Exception as exc:
        message = 'Runner 未分配取消自动重试失败：%s' % exc
        print(message, file=sys.stderr)
        append_step_summary('\n### Runner 未分配取消自动重试\n\n- 动作：执行失败（%s）\n' % message)
        return 1


if __name__ == '__main__':
    sys.exit(main())
