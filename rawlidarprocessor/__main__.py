"""python -m rawlidarprocessor            open the app
python -m rawlidarprocessor CAPTURE_DIR OUTPUT_DIR [options]   process one capture without the window
"""
import argparse
import json
import sys

from . import APP_NAME, __version__, pipeline, settings as settings_module


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        from .gui import main as gui_main
        return gui_main()
    parser = argparse.ArgumentParser(prog=APP_NAME, description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('capture'), parser.add_argument('output')
    parser.add_argument('--formats', help='Comma-separated: ' + ','.join(settings_module.FORMATS) +
                        ' (default: the saved settings, initially e57,rcs)')
    parser.add_argument('--units', choices=settings_module.UNITS)
    parser.add_argument('--origin', choices=settings_module.ORIGINS)
    parser.add_argument('--no-level', action='store_true'), parser.add_argument('--no-square', action='store_true')
    parser.add_argument('--loop-closure', action='store_true')
    parser.add_argument('--threads', type=int)
    parser.add_argument('--version', action='version', version=f'{APP_NAME} {__version__}')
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
    last = [None]

    def progress(stage, fraction, message):
        line = f'[{pipeline.STAGE_LABELS[stage]}] {message}'
        if line != last[0] and (fraction is None or fraction in (0.0, 1.0) or stage != 'export'):
            print(line, flush=True)
            last[0] = line
    try:
        report = pipeline.run(args.capture, args.output, settings, progress)
    except pipeline.PipelineError as error:
        print(f'ERROR: {error}', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
