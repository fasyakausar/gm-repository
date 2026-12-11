# api_utils.py
import json
from odoo import http, _
import werkzeug.exceptions

def check_authorization():
    """Memeriksa header Authorization dengan password di setting.config (server='mc')."""
    request_auth_header = http.request.httprequest.headers.get('Authorization')
    if not request_auth_header:
        raise werkzeug.exceptions.Unauthorized(_('Authorization header not found.'))

    config_record = http.request.env['setting.config'].sudo().search([
        ('vit_config_server', '=', 'mc')
    ], limit=1)

    if not config_record or not config_record.vit_config_password:
        raise werkzeug.exceptions.Unauthorized(_('No configuration found.'))

    if request_auth_header != config_record.vit_config_password:
        raise werkzeug.exceptions.Unauthorized(_('Invalid authorization header.'))


def get_authenticated_env(server_key='mc'):
    """
    Cari user berdasarkan vit_config_username di setting.config (server_key),
    lalu kembalikan environment dengan user tersebut.
    Raise werkzeug.exceptions.Unauthorized jika gagal.
    """
    config = http.request.env['setting.config'].sudo().search([
        ('vit_config_server', '=', server_key)
    ], limit=1)

    if not config:
        raise werkzeug.exceptions.Unauthorized(_('Configuration not found.'))

    user = http.request.env['res.users'].sudo().search([
        ('login', '=', config.vit_config_username),
        ('active', '=', True),
    ], limit=1)

    if not user:
        raise werkzeug.exceptions.Unauthorized(_('Authentication failed. User not found.'))

    return http.request.env(user=user.id)


def paginate_records(model, domain, pageSize, page):
    pageSize = int(pageSize)
    page = max(1, int(page))
    offset = pageSize * (page - 1)
    total_records = http.request.env[model].sudo().search_count(domain)
    records = http.request.env[model].sudo().search(domain, limit=pageSize, offset=offset)
    return records, total_records


def serialize_response(data, total_records, total_pages):
    response_data = {
        'status': 200,
        'message': 'success',
        'data': data,
        'total_records': total_records,
        'total_pages': total_pages,
    }
    return werkzeug.wrappers.Response(
        status=200,
        content_type='application/json; charset=utf-8',
        response=json.dumps(response_data)
    )


def parse_company_ids(value):
    """
    Normalisasi input company_id menjadi list[int].
    Menerima: 1, "1", "1,2", [1, 2], ["1", "2"]. None / "" / [] -> [].
    Raise ValueError jika ada nilai yang bukan angka.
    """
    if value in (None, '', False):
        return []
    if isinstance(value, (list, tuple, set)):
        raw = list(value)
    elif isinstance(value, str):
        raw = [v for v in value.split(',') if v.strip()]
    else:
        raw = [value]
    try:
        return [int(str(v).strip()) for v in raw]
    except (TypeError, ValueError):
        raise ValueError(f"Invalid company_id: {value!r}")


def resolve_companies(env, company_id=None, default=None):
    """
    Tentukan company tujuan untuk API POST.

    - company_id diisi  -> hanya company tersebut (harus ada & aktif)
    - company_id kosong -> `default` jika diberikan, selain itu semua company aktif

    Return (companies_recordset, error_message_or_None).
    """
    Company = env['res.company'].sudo()
    try:
        ids = parse_company_ids(company_id)
    except ValueError as e:
        return Company.browse(), str(e)

    if not ids:
        if default is not None:
            return default, None
        return Company.search([('active', '=', True)]), None

    companies = Company.search([('id', 'in', ids), ('active', '=', True)])
    missing = sorted(set(ids) - set(companies.ids))
    if missing:
        return Company.browse(), f"Company ID {', '.join(map(str, missing))} not found or inactive."
    return companies, None


def resolve_single_company(env, company_id=None, company_name=None):
    """
    Cari satu company berdasarkan company_id (prioritas) atau company_name.
    Return (company_record_or_None, error_message_or_None).
    """
    Company = env['res.company'].sudo()
    if company_id not in (None, '', False):
        try:
            ids = parse_company_ids(company_id)
        except ValueError as e:
            return None, str(e)
        if len(ids) != 1:
            return None, "company_id must be a single company for this endpoint."
        company = Company.browse(ids[0]).exists()
        if not company:
            return None, f"Company ID {ids[0]} not found."
        return company, None
    if company_name:
        company = Company.search([('name', '=', company_name)], limit=1)
        if not company:
            return None, f"Company '{company_name}' not found."
        return company, None
    return None, "Field 'company_id' or 'company_name' is required."


def company_matches(record, company_id):
    """True jika company record termasuk dalam filter company_id (boleh '1,2')."""
    try:
        ids = parse_company_ids(company_id)
    except ValueError:
        return False
    if not ids:
        return True
    return bool(record) and record.company_id.id in ids


def serialize_error_response(error_description):
    return werkzeug.wrappers.Response(
        status=400,
        content_type='application/json; charset=utf-8',
        response=json.dumps({
            'error': 'Error',
            'error_descrip': error_description,
        })
    )