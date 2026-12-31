"""python -m rawlidarprocessor            open the app
python -m rawlidarprocessor CAPTURE_DIR OUTPUT_DIR [options]   process one capture without the window
python -m rawlidarprocessor CAPTURE_DIR [CAPTURE_DIR ...] OUTPUT_DIR [options]
                                         process several captures; a CAPTURE_DIR may also be a
                                         folder that holds capture folders (one level down)
On Windows a CAPTURE_DIR may be a scan on a Raven's SD card (F:\\data\\NAME), or the card's drive
(F:\\) for every scan on it.
"""
import argparse
import json
import signal
import sys

from . import APP_NAME, __version__, pipeline, settings as settings_module


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        from .gui import main as gui_main
        return gui_main()
    if argv[0] == '--batch-child':  # internal: one capture of a batch, see batch.py
        from .batch import child_main
        return child_main(argv[1:])
    parser = argparse.ArgumentParser(prog=APP_NAME, description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('capture', nargs='+', help='Capture folder(s), or folder(s) holding capture folders')
    parser.add_argument('output')
    parser.add_argument('--formats', help='Comma-separated: ' + ','.join(settings_module.FORMATS) +
                        ' (default: the saved settings, initially e57,rcs)')
    parser.add_argument('--units', choices=settings_module.UNITS)
    parser.add_argument('--origin', choices=settings_module.ORIGINS)
    parser.add_argument('--no-level', action='store_true'), parser.add_argument('--no-square', action='store_true')
    parser.add_argument('--loop-closure', action='store_true')
    parser.add_argument('--steam-filter', choices=settings_module.STEAM_CHOICES, metavar='LEVEL',
                        help='Remove steam, smoke and dust: ' + ', '.join(settings_module.STEAM_CHOICES) + ' (default: off)')
    parser.add_argument('--moving-filter', choices=settings_module.MOVING_CHOICES, metavar='LEVEL',
                        help='Remove people and things that moved: ' + ', '.join(settings_module.MOVING_CHOICES) + ' (default: off)')
    parser.add_argument('--noise-filter', choices=settings_module.NOISE_CHOICES, metavar='LEVEL',
                        help='Remove stray points: ' + ', '.join(settings_module.NOISE_CHOICES) + ' (default: off)')
    parser.add_argument('--thin', type=float, metavar='CM', choices=settings_module.THIN_CHOICES_CM,
                        help='Keep one point per cube this many cm across (' +
                             ', '.join(f'{c:g}' for c in settings_module.THIN_CHOICES_CM) + '; 0 = off, the default)')
    parser.add_argument('--smooth', metavar='LEVEL', choices=settings_module.SMOOTH_CHOICES,
                        help='Smooth surfaces: ' + ', '.join(settings_module.SMOOTH_CHOICES) +
                             ' (default: off; --smooth alone means gentle)')
    parser.add_argument('--threads', type=int)
    parser.add_argument('--jobs', metavar='auto|1|N',
                        help='Several captures: auto (default: decided from cores and RAM), 1 = one at a '
                             f'time, N = up to N at once (at most {settings_module.MAX_BATCH_JOBS})')
    parser.add_argument('--version', action='version', version=f'{APP_NAME} {__version__}')
    argv = list(argv)
    for at, word in enumerate(argv):  # --smooth without a level: gentle, as it was before there were levels
        if word == '--smooth' and (at + 1 == len(argv) or argv[at + 1] not in settings_module.SMOOTH_CHOICES):
            argv[at] = '--smooth=gentle'
    args = parser.parse_args(argv)
    settings = settings_module.load()  # the command line never changes the saved settings
    if args.formats:
        wanted = {f.strip().lower().lstrip('.') for f in args.formats.split(',') if f.strip()}
        unknown = wanted - set(settings_module.FORMATS)
        if unknown:
            parser.error(f'Unknown format: {", ".join(sorted(unknown))}')
        settings['formats'] = {ext: ext in wanted for ext in settings_module.FORMATS}
    for key, value in (('units', args.units), ('origin', args.origin), ('threads', args.threads)):
        if value is not None:
            settings[key] = value
    if args.no_level:
        settings['level_floor'] = False
    if args.no_square:
        settings['square_walls'] = False
    if args.loop_closure:
        settings['loop_closure'] = True
    if args.thin is not None:
        settings['thin_spacing_cm'] = args.thin
    if args.steam_filter is not None:
        settings['steam_filter'] = args.steam_filter
    if args.moving_filter is not None:
        settings['moving_filter'] = args.moving_filter
    if args.noise_filter is not None:
        settings['noise_filter'] = args.noise_filter
    if args.smooth is not None:
        settings['smooth'] = args.smooth
    if args.jobs is not None:
        jobs = args.jobs.strip().lower()
        if jobs == 'auto':
            settings['batch_jobs'] = 0
        elif jobs.isdigit() and 1 <= int(jobs) <= settings_module.MAX_BATCH_JOBS:
            settings['batch_jobs'] = int(jobs)
        else:
            parser.error(f'--jobs must be auto or 1..{settings_module.MAX_BATCH_JOBS}')
    from . import batch
    if len(args.capture) == 1 and (batch.looks_like_capture(args.capture[0])
                                   or not pipeline.is_folder(args.capture[0])):
        return _single(args.capture[0], args.output, settings)
    captures, problems = batch.expand(args.capture)
    for path, problem in problems:
        print(f'ERROR: {problem}', file=sys.stderr)
    if not captures:
        return 1
    if len(captures) == 1 and not problems:
        return _single(captures[0], args.output, settings)
    return _batch(batch, captures, args.output, settings) or (1 if problems else 0)


def _single(capture, output, settings):
    last = [None]

    def progress(stage, fraction, message):
        line = f'[{pipeline.STAGE_LABELS[stage]}] {message}'
        if line != last[0]:                                    # once per step; the fraction is for the window
            print(line, flush=True)
            last[0] = line
    try:
        report = pipeline.run(capture, output, settings, progress)
    except pipeline.PipelineError as error:
        print(f'ERROR: {error}', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


def _batch(batch, captures, output, settings):
    plan = batch.plan_for(len(captures), settings['batch_jobs'], threads=settings['threads'])
    print(f'{len(captures)} captures, {plan.reason}', flush=True)
    names = [pipeline.Path(c).name for c in captures]
    width = max(len(name) for name in names)
    last = {}

    def progress(index, state, stage, fraction, message):
        label = pipeline.STAGE_LABELS.get(stage, '')
        line = f'{names[index]:<{width}}  {state:<9} {label + ": " if label and state in ("running", "waiting") else ""}{message}'
        if last.get(index) != line:
            print(line, flush=True)
            last[index] = line
    def interrupt(*_):
        raise KeyboardInterrupt()
    # Ctrl+C and a plain kill both stop every capture (run_batch kills its children on the way
    # out); SIGINT is set explicitly because a shell starts background jobs with it ignored.
    signal.signal(signal.SIGINT, interrupt)
    if hasattr(signal, 'SIGTERM'):
        signal.signal(signal.SIGTERM, interrupt)
    try:
        report = batch.run_batch(captures, output, settings, progress, plan=plan)
    except KeyboardInterrupt:
        print('Cancelled', file=sys.stderr)
        return 130
    items = report.pop('items')
    print()
    for item in items:
        outputs = ', '.join(pipeline.Path(o['path']).name for o in item.outputs)
        seconds = f' in {item.seconds:.0f} s' if item.seconds is not None else ''
        print(f'{item.name:<{width}}  {item.state.upper()}{seconds}  {outputs or item.error}')
        if item.details:
            print('    ' + item.details.strip().replace('\n', '\n    '))
    counts = report['counts']
    print(f"\n{counts['ok']} done, {counts['failed']} failed, {counts['cancelled']} cancelled in "
          f"{report['seconds']:.0f} s" + (f"; report: {report['report_path']}" if report.get('report_path') else ''))
    return 0 if counts['ok'] == len(items) else 1


if __name__ == '__main__':
    sys.exit(main())
