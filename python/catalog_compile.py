"""Complete link-only catalog rows without rebuilding the workbook."""
import os
import tempfile
from pathlib import Path


def compile_catalog(args, fields, complete, validate, optional_fields=(), personal_field_pattern=None,
                    *, preset_fields=(), new_column=None, fill_extras=None):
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
        if len(header) != len(set(header)) or not required <= set(header) or not set(header) <= required | optional | personal:
            raise ValueError('XLSX requires: ' + ', '.join(fields) + ('; optional: ' + ', '.join(optional_fields) if optional_fields else ''))
        changed = False
        if new_column and new_column.casefold() not in header:
            index = header.index('enable') + 1
            header.insert(index, new_column.casefold())
            sheet.insert_cols(index + 1)
            sheet.cell(1, index + 1, new_column)
            changed = True
        columns = {name: i + 1 for i, name in enumerate(header)}
        count = 0
        for number, cells in enumerate(sheet.iter_rows(min_row=2), 2):
            values = [str(c.value if c.value is not None else '').strip() for c in cells]
            if not any(values):
                continue
            if any(c.data_type in ('f', 'e') for c in cells) or any(values[len(header):]):
                raise ValueError(f'XLSX row {number}: unexpected cells or formulas')
            row = dict(zip(header, values))
            link_only = row['link'] and not any(
                value for key, value in row.items()
                if key not in ('link', 'enable') and key not in optional
                and key not in personal and key not in preset_fields
            )
            if link_only:
                if row.get('enable', '').lower() not in ('', 'x'):
                    raise ValueError(f'XLSX row {number}: enabled must be X or empty')
                print(f'COMPILE row {number}', flush=True)
                count += 1
            if args.dry_run:
                continue
            try:
                metadata = complete(row['link']) if link_only else {}
                if fill_extras:
                    metadata.update(fill_extras(row | metadata))
            except (ValueError, RuntimeError, OSError) as exc:
                raise ValueError(f'XLSX row {number}: {exc}') from None
            for key, value in metadata.items():
                if key in personal:
                    continue
                if (key == 'enable' or key in optional) and row.get(key):
                    continue
                if key in optional and key not in columns:
                    continue
                changed = True
                cell = sheet.cell(number, columns[key], value)
                if isinstance(value, str):
                    cell.data_type = 's'
        if changed and not args.dry_run:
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
