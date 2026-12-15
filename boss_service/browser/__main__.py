"""Windows account browser entry point."""
import argparse
import json

from ..protocol import AgentError, uuid_string
from .account_profile import PROFILE_NAME, account_key, account_lock, worker_state
from .account_store import AccountStore
from .native_login import open_native_login
from .windows_runner import WindowsPlaywrightRunner
from .workbench import account_browser, _report, serve


def accounts(args):
    store = AccountStore()
    action = args.action
    if action == 'list':
        return [dict(record.public(), worker_state=worker_state(record.key)) for record in store.list()]
    key = account_key(args.account)
    if action == 'add':
        record = store.ensure(key, label=args.label)
    elif action in ('enable', 'disable'):
        if store.get(key) is None:
            raise AgentError('BOSS_ACCOUNT_NOT_FOUND')
        # Serialize policy changes with browser startup and shutdown for this account.
        with account_lock(key) as directory:
            profile = directory / PROFILE_NAME
            if profile.is_dir() and WindowsPlaywrightRunner.profile_processes(profile):
                raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
            record = store.set_status(key, 'enabled' if action == 'enable' else 'disabled')
    else:
        record = store.get(key)
        if record is None:
            raise AgentError('BOSS_ACCOUNT_NOT_FOUND')
    return dict(record.public(), worker_state=worker_state(key))


def run(args):
    if args.command == 'publication':
        record = AccountStore().publication(account_key(args.account), uuid_string(args.publication_id))
        if record is None:
            raise AgentError('BOSS_PUBLICATION_NOT_FOUND')
        print(json.dumps(record, ensure_ascii=False, indent=2), flush=True)
        return
    if args.command == 'accounts':
        print(json.dumps(accounts(args), ensure_ascii=False, indent=2), flush=True)
        return
    if args.command in ('login', 'native-login'):
        open_native_login(args.account, recruiter_entry=args.recruiter_entry)
        return
    if args.command == 'workbench':
        serve(args.account, recover=args.recover)
        return
    with account_browser(AccountStore(), args.account, recover=args.recover) as workbench:
        runner = workbench.runner
        if runner.page_state() in ('page_blank', 'page_waiting', 'page_retry'):
            workbench.track(runner.open_login_entry)
        # Pump initial navigation events and allow the SPA to render.
        feedback = workbench.verify(attempts=13)
        if args.command != 'verify':
            workbench.command(f'bind {args.recruiter}|{args.company}')
            argument = args.draft if args.command == 'prepare' else args.title
            result = workbench.job(args.command, argument)
            if result.get('state') == 'awaiting_confirmation':
                result = {'state': 'prepared_only', 'snapshot': result['snapshot']}
            feedback = json.dumps(result, ensure_ascii=False, indent=2)
    print(feedback, flush=True)


def main():
    parser = argparse.ArgumentParser(description='BOSS Windows 持久账号浏览器')
    commands = parser.add_subparsers(dest='command', required=True)
    actions = commands.add_parser('accounts', help='管理本机独立账号').add_subparsers(dest='action', required=True)
    for action in ('list', 'show', 'add', 'enable', 'disable'):
        command = actions.add_parser(action)
        if action != 'list':
            command.add_argument('--account', required=True)
        if action == 'add':
            command.add_argument('--label', help='本地显示名，不填写手机号或凭证')
    for name in ('workbench', 'login', 'native-login', 'verify', 'prepare', 'inspect'):
        command = commands.add_parser(name)
        native = name in ('login', 'native-login')
        command.add_argument('--account', required=native, default=None if native else 'default',
                             help='本机账号环境标识，小写字母/数字/连字符/下划线')
        if name != 'native-login':
            command.add_argument('--recover', action='store_true', help='兼容旧命令；已确认进程退出后默认重开原环境')
        if native:
            entry = command.add_mutually_exclusive_group()
            entry.add_argument('--recruiter-entry', action='store_true', help='打开 BOSS 招聘端入口（默认）')
            entry.add_argument('--general-entry', action='store_false', dest='recruiter_entry',
                               help='改用通用登录入口')
            command.set_defaults(recruiter_entry=True)
        if name in ('prepare', 'inspect'):
            command.add_argument('--recruiter', required=True)
            command.add_argument('--company', required=True)
            command.add_argument('draft' if name == 'prepare' else 'title')
    publication = commands.add_parser('publication', help='查询已写入本机的发布结果，不打开浏览器')
    publication.add_argument('--account', required=True)
    publication.add_argument('publication_id')
    try:
        run(parser.parse_args())
    except (AgentError, OSError, ValueError) as error:
        _report(error)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
