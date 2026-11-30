"""Command line for generating and replaying synthetic option sessions."""
import argparse
from datetime import date
from pathlib import Path
from random import Random

from .replay import BOTS, run
from .synthetic import CASES, generate


TARGETS = ('iv_crush', 'expiry_day', 'false_breakout', 'liquidity_disappears', 'normal')
EXTRA_CONTROLS = ('uptrend', 'downtrend', 'squeeze_up', 'squeeze_down', 'v_reversal',
                  'gap_reversal', 'wide_range', 'random')


def confirmation_roster():
    controls = [name for name in CASES if name not in TARGETS]
    names = ([name for name in TARGETS for _ in range(20)]
             + [name for name in controls for _ in range(2)]
             + [name for name in EXTRA_CONTROLS for _ in range(2)])
    Random(2026113094).shuffle(names)
    return names


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='command', required=True)
    data = commands.add_parser('generate', help='Build timestamped synthetic option tapes')
    data.add_argument('--output', type=Path, required=True)
    roster = data.add_mutually_exclusive_group()
    roster.add_argument('--scenario', action='append', choices=CASES,
                        help='Repeat to choose scenario order. Default: one of each scenario.')
    roster.add_argument('--confirmation', action='store_true', help='Regenerate the fixed 150-session study')
    data.add_argument('--seed', type=int)
    data.add_argument('--first-date', type=date.fromisoformat)
    replay = commands.add_parser('replay', help='Run one or all three paper strategies')
    replay.add_argument('--source', type=Path, required=True)
    replay.add_argument('--output', type=Path, required=True)
    replay.add_argument('--wallet', type=float, default=25000.0)
    replay.add_argument('--bot', action='append', choices=BOTS, help='Repeat to select bots. Default: all three.')
    args = cli.parse_args()
    try:
        if args.command == 'generate':
            if args.confirmation:
                if args.seed is not None or args.first_date is not None:
                    cli.error('--confirmation uses fixed seeds and fictional dates')
                count = generate(args.output, confirmation_roster(), seed=798300, first_date=date(2036, 1, 7))
            else:
                count = generate(args.output, args.scenario or CASES,
                                 seed=10000 if args.seed is None else args.seed,
                                 first_date=args.first_date or date(2037, 1, 5))
            print(f'Generated {count} synthetic sessions in {args.output}')
        else:
            def progress(index, total):
                if index % 10 == 0 or index == total:
                    print(f'{index}/{total} replayed', flush=True)

            results = run(args.source, args.output, args.wallet, args.bot or BOTS, progress=progress)
            for row in results:
                print(f"{row['bot']}: {row['wins']}/{row['sessions']} profitable sessions, "
                      f"net Rs {row['net']:,.2f}, {row['status']}")
    except (OSError, ValueError, KeyError) as exc:
        cli.error(str(exc))


if __name__ == '__main__':
    main()
