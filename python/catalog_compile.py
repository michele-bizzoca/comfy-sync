"""Complete link-only catalog rows without rebuilding the workbook."""
import os
import tempfile
from pathlib import Path


def compile_catalog(args, fields, complete, validate, optional_fields=(), personal_field_pattern=None, legacy_field_pattern=None, fixed_optional_fields=False, row_defaults=None):
    from openpyxl import load_workbook
    destination = args.database.resolve(strict=True)
    workbook = load_workbook(destination, keep_links=False)
    try:
        sheet = workbook.worksheets[0]
        header = [str(c.value or '').strip().casefold() for c in sheet[1]]
        while header and not header[-1]:
            header.pop()
        required = {f.casefold() for f in fields}
        optional = {f.casefold() for f in optional_fields}
        personal = {name for name in header if personal_field_pattern is not None
                    and personal_field_pattern.fullmatch(name)}
        legacy = {name for name in header if legacy_field_pattern is not None
                  and legacy_field_pattern.fullmatch(name)}
        if len(header) != len(set(header)) or not required <= set(header) or not set(header) <= required | optional | personal | legacy:
            raise ValueError('XLSX requires: ' + ', '.join(fields) + ('; optional: ' + ', '.join(optional_fields) if optional_fields else ''))
        def ensure_optional_columns():
            position = header.index('enable') + 1
            changed = False
            for field in optional_fields:
                key = field.casefold()
                if key in header:
                    position = header.index(key) + 1
                    continue
                sheet.insert_cols(position + 1)
                sheet.cell(1, position + 1, field)
                header.insert(position, key)
                position += 1
                changed = True
            return changed

        changed = (fixed_optional_fields and not args.dry_run
                   and args.command == 'compile' and ensure_optional_columns())
        columns = {name: i + 1 for i, name in enumerate(header)}
        count = 0
        for number in range(2, sheet.max_row + 1):
            cells = sheet[number]
            values = [str(c.value if c.value is not None else '').strip() for c in cells]
            if not any(values):
                continue
            if any(c.data_type in ('f', 'e') for c in cells) or any(values[len(header):]):
                raise ValueError(f'XLSX row {number}: unexpected cells or formulas')
            row = dict(zip(header, values))
            if row_defaults is not None and not args.dry_run and args.command == 'compile':
                for key, value in row_defaults(row).items():
                    if key in columns and not row.get(key):
                        sheet.cell(number, columns[key], value)
                        row[key] = str(value)
                        changed = True
            # Enable is an independent selection flag, not model metadata.
            if not row['link'] or any(v for k, v in row.items() if k not in ('link', 'enable') and k not in optional and k not in personal and k not in legacy):
                continue
            if row.get('enable', '').lower() not in ('', 'x'):
                raise ValueError(f'XLSX row {number}: enabled must be X or empty')
            print(f'COMPILE row {number}', flush=True)
            count += 1
            if args.dry_run:
                continue
            try:
                metadata = complete(row['link'])
            except (ValueError, RuntimeError, OSError) as exc:
                raise ValueError(f'XLSX row {number}: {exc}') from None
            if fixed_optional_fields and ensure_optional_columns():
                columns = {name: i + 1 for i, name in enumerate(header)}
            for key, value in metadata.items():
                if key in personal:
                    continue
                if (key == 'enable' or key in optional) and row.get(key):
                    continue
                if key in optional and key not in columns:
                    continue
                cell = sheet.cell(number, columns[key], value)
                if isinstance(value, str):
                    cell.data_type = 's'
        if (count or changed) and not args.dry_run:
            with tempfile.TemporaryDirectory(prefix='.compile-', dir=destination.parent) as tmp:
                staged = Path(tmp) / 'catalog.xlsx'
                workbook.save(staged)
                validate(staged)
                os.replace(staged, destination)
        elif not count and args.command == 'compile':
            validate(destination)
        if count or args.command == 'compile':
            print(f'{count} link-only rows' + (' (dry run)' if args.dry_run else ' completed'))
        return count
    finally:
        workbook.close()
