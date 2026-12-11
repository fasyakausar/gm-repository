from odoo import http, api, SUPERUSER_ID
from concurrent.futures import ThreadPoolExecutor, as_completed
from odoo.http import request
import werkzeug.exceptions
import requests
from datetime import datetime
import json
import logging
import base64
import time
from itertools import groupby
from odoo.exceptions import AccessError
from .api_utils import check_authorization, get_authenticated_env, resolve_companies, resolve_single_company
from psycopg2.extras import execute_values

_logger = logging.getLogger(__name__)


import json
from odoo import http
from odoo.http import request
import logging

_logger = logging.getLogger(__name__)

class POSTMasterTax(http.Controller):
    @http.route('/api/master_tax', type='json', auth='none', methods=['POST'], csrf=False)
    def post_master_tax(self, **kw):
        try:
            config = request.env['setting.config'].sudo().search(
                [('vit_config_server', '=', 'mc')], limit=1
            )
            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}
 
            uid = request.session.authenticate(
                request.session.db,
                config.vit_config_username,
                config.vit_config_password_api
            )
            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}
 
            env = request.env(user=request.env.ref('base.user_admin').id)
 
            json_data = request.get_json_data()
            items = json_data.get('items', [])
            if isinstance(items, dict):
                items = [items]
            elif not isinstance(items, list):
                return {'status': "Failed", 'code': 400, 'message': "'items' must be a list."}
            if not items:
                return {'status': "Failed", 'code': 400, 'message': "'items' list is empty."}
 
            # company_id (opsional, payload level): batasi company tujuan. Default: semua company aktif
            companies, company_err = resolve_companies(env, json_data.get('company_id'))
            if company_err:
                return {'status': "Failed", 'code': 400, 'message': company_err}
            if not companies:
                return {'status': "Failed", 'code': 404, 'message': "No active companies found."}
 
            created, updated, failed = [], [], []
 
            for item in items:
                try:
                    tax_name = item.get('name')
                    if not tax_name:
                        failed.append({
                            'data': item,
                            'message': "Missing tax 'name'",
                            'company_id': None,
                            'company_name': None,
                            'id': None
                        })
                        continue
 
                    valid_amount_types = ['percent', 'fixed', 'division', 'group']
                    amount_type = item.get('amount_type', 'percent')
                    if amount_type not in valid_amount_types:
                        failed.append({
                            'data': item,
                            'message': f"Invalid amount_type '{amount_type}'",
                            'company_id': None,
                            'company_name': None,
                            'id': None
                        })
                        continue
 
                    # ✅ Active/Archive boolean validation
                    active = item.get('active', True)
                    if not isinstance(active, bool):
                        if isinstance(active, str):
                            active = active.lower() not in ['false', '0', 'no']
                        else:
                            active = bool(active)
 
                    # company_id per item (opsional) meng-override company_id payload
                    item_companies, item_company_err = resolve_companies(env, item.get('company_id'), default=companies)
                    if item_company_err:
                        failed.append({
                            'data': item,
                            'company_id': item.get('company_id'),
                            'company_name': None,
                            'message': item_company_err,
                            'id': None
                        })
                        continue

                    for company in item_companies:
                        savepoint_name = f'company_{company.id}_tax_{tax_name}'
                        try:
                            env.cr.execute(f'SAVEPOINT "{savepoint_name}"')
 
                            tax_group = env['account.tax.group'].sudo().search([
                                ('company_id', '=', company.id),
                                ('name', 'ilike', "Taxes")
                            ], limit=1)
 
                            # ✅ Cari juga tax yang sudah diarchive
                            existing_tax = env['account.tax'].sudo().with_context(active_test=False).search([
                                ('name', '=', tax_name),
                                ('company_id', '=', company.id)
                            ], limit=1)
 
                            tax_data = {
                                'name': tax_name,
                                'description': item.get('description'),
                                'amount_type': item.get('amount_type', 'percent'),
                                'active': active,  # ✅ TAMBAHAN
                                'amount': item.get('amount', 0),
                                'invoice_label': item.get('invoice_label'),
                                'company_id': company.id,
                                'create_uid': uid,
                                'tax_group_id': tax_group.id if tax_group else False,
                            }
 
                            if existing_tax:
                                update_data = {k: v for k, v in tax_data.items() if k != 'company_id'}
                                existing_tax.sudo().write(update_data)
                                updated.append({
                                    'id': existing_tax.id,
                                    'name': existing_tax.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'active': existing_tax.active,  # ✅ TAMBAHAN
                                    'action': 'archived' if not existing_tax.active else 'updated'  # ✅ TAMBAHAN
                                })
                            else:
                                new_tax = env['account.tax'].sudo().create(tax_data)
                                created.append({
                                    'id': new_tax.id,
                                    'name': new_tax.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'active': new_tax.active,  # ✅ TAMBAHAN
                                    'action': 'created'
                                })
 
                            env.cr.execute(f'RELEASE SAVEPOINT "{savepoint_name}"')
 
                        except Exception as e:
                            try:
                                env.cr.execute(f'ROLLBACK TO SAVEPOINT "{savepoint_name}"')
                            except:
                                pass
                            failed.append({
                                'data': item,
                                'company_id': company.id,
                                'company_name': company.name,
                                'message': f"Error: {str(e)}",
                                'id': None
                            })
 
                except Exception as e:
                    failed.append({
                        'data': item,
                        'company_id': None,
                        'company_name': None,
                        'message': f"Error: {str(e)}",
                        'id': None
                    })
 
            env.cr.commit()
 
            return {
                'code': 200 if not failed else 207,
                'status': 'success' if not failed else 'partial_success',
                'total_companies_processed': len(companies),
                'summary': {
                    'total_created': len(created),
                    'total_updated': len(updated),
                    'total_failed': len(failed)
                },
                'created_taxes': created,
                'updated_taxes': updated,
                'failed_taxes': failed
            }
 
        except Exception as e:
            try:
                request.env.cr.rollback()
            except:
                pass
            _logger.error(f"Failed to process tax: {str(e)}")
            return {'status': 'Failed', 'code': 500, 'message': f"Failed to process tax: {str(e)}"}
        
class POSTEmployee(http.Controller):
    @http.route('/api/hr_employee', type='http', auth='none', methods=['POST'], csrf=False)
    def post_employee(self, **kw):
        try:
            config = request.env['setting.config'].sudo().search([('vit_config_server', '=', 'mc')], limit=1)
            if not config:
                return request.make_json_response({'status': "Failed", 'code': 500, 'message': "Configuration not found."})
 
            uid = request.session.authenticate(request.session.db, config.vit_config_username, config.vit_config_password_api)
            if not uid:
                return request.make_json_response({'status': "Failed", 'code': 401, 'message': "Authentication failed."})
 
            env = request.env(user=request.env.ref('base.user_admin').id)
 
            data = json.loads(request.httprequest.data.decode('utf-8'))
 
            items = data.get('items', [])
            if not isinstance(items, list):
                return request.make_json_response({'status': "Failed", 'code': 400, 'message': "'items' must be a list."})
 
            # company_id (opsional, payload level): batasi company tujuan. Default: semua company aktif
            companies, company_err = resolve_companies(env, data.get('company_id'))
            if company_err:
                return request.make_json_response({'status': "Failed", 'code': 400, 'message': company_err})
            if not companies:
                return request.make_json_response({'status': "Failed", 'code': 404, 'message': "No active companies found."})
 
            created = []
            updated = []
            failed = []
 
            for data_item in items:
                try:
                    employee_code = data_item.get('employee_code')
                    if not employee_code:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': "Missing employee_code",
                            'id': None
                        })
                        continue
 
                    # ✅ Active/Archive boolean validation
                    active = data_item.get('active', True)
                    if not isinstance(active, bool):
                        if isinstance(active, str):
                            active = active.lower() not in ['false', '0', 'no']
                        else:
                            active = bool(active)
 
                    # company_id per item (opsional) meng-override company_id payload
                    item_companies, item_company_err = resolve_companies(env, data_item.get('company_id'), default=companies)
                    if item_company_err:
                        failed.append({
                            'data': data_item,
                            'company_id': data_item.get('company_id'),
                            'company_name': None,
                            'message': item_company_err,
                            'id': None
                        })
                        continue

                    for company in item_companies:
                        try:
                            # ✅ Cari juga employee yang sudah diarchive
                            existing_employee = env['hr.employee'].sudo().with_context(active_test=False).search([
                                ('vit_employee_code', '=', employee_code),
                                ('company_id', '=', company.id)
                            ], limit=1)
 
                            department_id = data_item.get('department_id')
                            if department_id:
                                department = env['hr.department'].sudo().search([
                                    ('id', '=', department_id),
                                    '|',
                                    ('company_id', '=', company.id),
                                    ('company_id', '=', False)
                                ], limit=1)
                                if not department:
                                    failed.append({
                                        'data': data_item,
                                        'company_id': company.id,
                                        'company_name': company.name,
                                        'message': f"Department with ID '{department_id}' not found in company '{company.name}'.",
                                        'id': None
                                    })
                                    continue
 
                            employee_data = {
                                'vit_employee_code': employee_code,
                                'name': data_item.get('name'),
                                'work_email': data_item.get('work_email'),
                                'work_phone': data_item.get('work_phone'),
                                'mobile_phone': data_item.get('mobile_phone'),
                                'create_uid': uid,
                                'private_street': data_item.get('address_home_id'),
                                'gender': data_item.get('gender'),
                                'birthday': data_item.get('birthdate'),
                                'is_sales': data_item.get('is_sales', False),
                                'company_id': company.id,
                                'department_id': department_id if department_id else False,
                                'active': active,  # ✅ TAMBAHAN
                            }
 
                            if existing_employee:
                                existing_employee.write(employee_data)
                                updated.append({
                                    'id': existing_employee.id,
                                    'employee_code': existing_employee.vit_employee_code,
                                    'name': existing_employee.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'active': existing_employee.active,  # ✅ TAMBAHAN
                                    'action': 'archived' if not existing_employee.active else 'updated'  # ✅ TAMBAHAN
                                })
                            else:
                                employee = env['hr.employee'].sudo().create(employee_data)
                                created.append({
                                    'id': employee.id,
                                    'employee_code': employee.vit_employee_code,
                                    'name': employee.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'active': employee.active,  # ✅ TAMBAHAN
                                    'action': 'created'
                                })
 
                        except Exception as e:
                            failed.append({
                                'data': data_item,
                                'company_id': company.id,
                                'company_name': company.name,
                                'message': f"Error: {str(e)}",
                                'id': None
                            })
 
                except Exception as e:
                    failed.append({
                        'data': data_item,
                        'company_id': None,
                        'company_name': None,
                        'message': f"Error: {str(e)}",
                        'id': None
                    })
 
            return request.make_json_response({
                'code': 200 if not failed else 207,
                'status': 'success' if not failed else 'partial_success',
                'total_companies_processed': len(companies),
                'created_employees': created,
                'updated_employees': updated,
                'failed_employees': failed
            })
 
        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process employees: {str(e)}", exc_info=True)
            return request.make_json_response({'status': "Failed", 'code': 500, 'message': f"Failed to process employees: {str(e)}"})


class POSTMasterBoM(http.Controller):
    @http.route('/api/master_bom', type='json', auth='none', methods=['POST'], csrf=False)
    def post_master_bom(self, **kw):
        try:
            # Authentication
            config = request.env['setting.config'].sudo().search([('vit_config_server', '=', 'mc')], limit=1)
            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}
            
            uid = request.session.authenticate(request.session.db, config.vit_config_username, config.vit_config_password_api)
            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}

            env = request.env(user=request.env.ref('base.user_admin').id)
            
            # company_id (opsional, payload level): batasi company tujuan. Default: semua company aktif
            companies, company_err = resolve_companies(env, (request.get_json_data() or {}).get('company_id'))
            if company_err:
                return {'status': "Failed", 'code': 400, 'message': company_err}
            if not companies:
                return {
                    'status': "Failed", 
                    'code': 404, 
                    'message': "No active companies found."
                }

            data = request.get_json_data()
            items = data.get('items', [])
            if not isinstance(items, list):
                items = [items]

            created = []  # To store successfully created BoMs
            updated = []  # To store successfully updated BoMs
            failed = []   # To store failed BoMs

            # Process each item
            for data_item in items:
                try:
                    product_tmpl_id = data_item.get('product_tmpl_id')
                    product_id = data_item.get('product_id')
                    quantity = data_item.get('quantity')
                    reference = data_item.get('reference')
                    type = data_item.get('type')
                    move_lines = data_item.get('move_lines', [])

                    if not product_tmpl_id or not product_id:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': "Missing product_tmpl_id or product_id",
                            'id': None
                        })
                        continue

                    # Validate product template
                    product_tmpl = env['product.template'].sudo().search([('default_code', '=', product_tmpl_id)], limit=1)
                    if not product_tmpl:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': f"Product Template with code '{product_tmpl_id}' not found.",
                            'id': None
                        })
                        continue
                    
                    # Validate product variant
                    product_variant = env['product.product'].sudo().search([('default_code', '=', product_id)], limit=1)
                    if not product_variant:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': f"Product Variant with code '{product_id}' not found.",
                            'id': None
                        })
                        continue

                    # Validate all products in move_lines
                    missing_products = []
                    for line in move_lines:
                        product_code = line.get('product_code')
                        product = env['product.product'].sudo().search([('default_code', '=', product_code)], limit=1)
                        if not product:
                            missing_products.append(product_code)

                    if missing_products:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': f"Products with codes {', '.join(missing_products)} not found.",
                            'id': None
                        })
                        continue

                    # Loop through all companies
                    # company_id per item (opsional) meng-override company_id payload
                    item_companies, item_company_err = resolve_companies(env, data_item.get('company_id'), default=companies)
                    if item_company_err:
                        failed.append({
                            'data': data_item,
                            'company_id': data_item.get('company_id'),
                            'company_name': None,
                            'message': item_company_err,
                            'id': None
                        })
                        continue

                    for company in item_companies:
                        try:
                            # Check if BoM already exists for this product and company
                            existing_bom = env['mrp.bom'].sudo().search([
                                ('product_tmpl_id', '=', product_tmpl.id),
                                ('product_id', '=', product_variant.id),
                                ('company_id', '=', company.id)
                            ], limit=1)
                            
                            bom_data = {
                                'product_tmpl_id': product_tmpl.id,
                                'product_id': product_variant.id,
                                'product_qty': quantity,
                                'code': reference,
                                'type': type,
                                'company_id': company.id
                            }

                            if existing_bom:
                                # Update existing BoM
                                existing_bom.write(bom_data)
                                
                                # Update BoM lines
                                if move_lines:
                                    # Clear existing lines
                                    existing_bom.bom_line_ids.unlink()
                                    
                                    # Create new lines
                                    bom_line_data = []
                                    for line in move_lines:
                                        line_product_code = line.get('product_code')
                                        line_product = env['product.product'].sudo().search([
                                            ('default_code', '=', line_product_code)
                                        ], limit=1)
                                        
                                        if line_product:
                                            bom_line_data.append((0, 0, {
                                                'product_id': line_product.id,
                                                'product_qty': line.get('product_qty', 1.0),
                                                'bom_id': existing_bom.id
                                            }))
                                    
                                    if bom_line_data:
                                        existing_bom.write({
                                            'bom_line_ids': bom_line_data
                                        })

                                updated.append({
                                    'id': existing_bom.id,
                                    'product_tmpl_id': product_tmpl.id,
                                    'product_id': product_variant.id,
                                    'code': existing_bom.code,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'action': 'updated'
                                })
                            else:
                                # Create new BoM
                                bom_master = env['mrp.bom'].sudo().create(bom_data)

                                # Create BoM lines
                                if move_lines:
                                    bom_line_data = []
                                    for line in move_lines:
                                        line_product_code = line.get('product_code')
                                        line_product = env['product.product'].sudo().search([
                                            ('default_code', '=', line_product_code)
                                        ], limit=1)
                                        
                                        if line_product:
                                            bom_line_data.append((0, 0, {
                                                'product_id': line_product.id,
                                                'product_qty': line.get('product_qty', 1.0),
                                                'bom_id': bom_master.id
                                            }))
                                    
                                    if bom_line_data:
                                        bom_master.write({
                                            'bom_line_ids': bom_line_data
                                        })

                                created.append({
                                    'id': bom_master.id,
                                    'product_tmpl_id': product_tmpl.id,
                                    'product_id': product_variant.id,
                                    'code': bom_master.code,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'action': 'created'
                                })

                        except Exception as e:
                            failed.append({
                                'data': data_item,
                                'company_id': company.id,
                                'company_name': company.name,
                                'message': f"Error: {str(e)}",
                                'id': None
                            })

                except Exception as e:
                    failed.append({
                        'data': data_item,
                        'company_id': None,
                        'company_name': None,
                        'message': f"Error: {str(e)}",
                        'id': None
                    })

            # Return response
            return {
                'code': 200,
                'status': 'success',
                'total_companies_processed': len(companies),
                'created_boms': created,
                'updated_boms': updated,
                'failed_boms': failed
            }

        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process BoMs: {str(e)}", exc_info=True)
            return {
                'status': "Failed", 
                'code': 500, 
                'message': f"Failed to process BoMs: {str(e)}"
            }

# =========================================================
# KONFIGURASI BATCH
# =========================================================
PRODUCT_SEARCH_CHUNK = 5000   # chunk saat preload produk dari DB
BATCH_CREATE_SIZE    = 500    # jumlah record per batch ORM create
BATCH_UPDATE_COMMIT  = 1000   # jumlah record per commit saat update
LINE_CREATE_CHUNK    = 5000
LINE_UPDATE_CHUNK    = 2000
 
# =========================================================
# FIELD MAPPING
# =========================================================
# Field yang ada di product_template (raw SQL aman)
TMPL_SCALAR_FIELDS = [
    'name', 'active', 'detailed_type', 'invoice_policy',
    'list_price', 'standard_price',
    'uom_id', 'uom_po_id', 'categ_id',
    'available_in_pos',
    'vit_sub_div', 'vit_item_kel', 'vit_item_type', 'brand',
    'gm_sub_category', 'gm_class', 'gm_manufacturer', 'gm_is_fixed_price',
    'old_item',
]
# Field yang ada di product_product (perlu update tabel kedua)
PP_SCALAR_FIELDS = [
    'default_code', 'barcode', 'active',
]
 
# Field M2M — tetap pakai ORM
M2M_FIELDS = ['pos_categ_ids', 'taxes_id']
 
# Field yang dibandingkan sebelum write
COMPARABLE_FIELDS = TMPL_SCALAR_FIELDS + ['default_code', 'barcode']
 
 
# =========================================================
# HELPER: SAVEPOINT
# =========================================================
class savepoint:
    def __init__(self, cr, name):
        self.cr   = cr
        self.name = name
 
    def __enter__(self):
        self.cr.execute(f"SAVEPOINT {self.name}")
        return self
 
    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.cr.execute(f"ROLLBACK TO SAVEPOINT {self.name}")
        else:
            self.cr.execute(f"RELEASE SAVEPOINT {self.name}")
        return False
 
 
# =========================================================
# HELPER: PARSE DATE (cached)
# =========================================================
_date_cache = {}
 
def parse_date(s):
    if not s:
        return None
    if s in _date_cache:
        return _date_cache[s]
    try:
        result = datetime.strptime(s.split('.')[0], '%Y-%m-%d %H:%M:%S')
    except Exception:
        result = None
    _date_cache[s] = result
    return result
 
# =========================================================
# BULK UPDATE PRICELIST LINES via executemany (raw SQL)
# =========================================================
def bulk_update_pricelist_lines(cr, updates):
    """
    updates: list of dict {line_id, fixed_price, percent_price, compute_price,
                           min_quantity, date_start, date_end, applied_on,
                           price_discount, price_surcharge, price_round,
                           price_min_margin, price_max_margin}
    Satu query UPDATE ... FROM (VALUES ...) untuk semua baris sekaligus.
    """
    if not updates:
        return
 
    rows = []
    for u in updates:
        rows.append((
            u['line_id'],
            u.get('fixed_price')    or 0.0,
            u.get('percent_price')  or 0.0,
            u.get('compute_price')  or 'fixed',
            u.get('min_quantity')   or 0.0,
            u.get('date_start'),
            u.get('date_end'),
            u.get('applied_on')     or '1_product',
            u.get('price_discount') or 0.0,
            u.get('price_surcharge')or 0.0,
            u.get('price_round')    or 0.0,
            u.get('price_min_margin') or 0.0,
            u.get('price_max_margin') or 0.0,
        ))
 
    # Gunakan modul psycopg2.extras.execute_values agar lebih efisien
    execute_values(cr, """
        UPDATE product_pricelist_item AS ppi
        SET
            fixed_price     = v.fixed_price::numeric,
            percent_price   = v.percent_price::numeric,
            compute_price   = v.compute_price,
            min_quantity    = v.min_quantity::numeric,
            date_start      = v.date_start::timestamp,
            date_end        = v.date_end::timestamp,
            applied_on      = v.applied_on,
            price_discount  = v.price_discount::numeric,
            price_surcharge = v.price_surcharge::numeric,
            price_round     = v.price_round::numeric,
            price_min_margin= v.price_min_margin::numeric,
            price_max_margin= v.price_max_margin::numeric
        FROM (VALUES %s) AS v(
            id, fixed_price, percent_price, compute_price,
            min_quantity, date_start, date_end, applied_on,
            price_discount, price_surcharge, price_round,
            price_min_margin, price_max_margin
        )
        WHERE ppi.id = v.id::int
    """, rows)

def bulk_sync_variant_active(cr, tmpl_ids):
    """
    Menyamakan product_product.active dengan product_template.active
    untuk daftar template_id tertentu, dalam SATU query.
    Aman dipanggil berulang (idempotent) - hanya menyentuh baris
    yang benar-benar berbeda (WHERE pp.active != pt.active).
    """
    if not tmpl_ids:
        return
 
    cr.execute("""
        UPDATE product_product AS pp
        SET active = pt.active
        FROM product_template AS pt
        WHERE pp.product_tmpl_id = pt.id
          AND pt.id = ANY(%s)
          AND pp.active != pt.active
    """, (list(tmpl_ids),))


# ── Tunable constants ────────────────────────────────────────────────────────
CHUNK_CREATE = 500   # rows per bulk INSERT  (tunable: 200–500)
CHUNK_UPDATE = 200   # rows per UPDATE loop  (tunable: 100–200)
# For 20K products × N companies the pre-fetch approach below keeps
# DB round-trips O(fields) instead of O(products).
# ─────────────────────────────────────────────────────────────────────────────
 
 
class POSTMasterItem(http.Controller):
 
    @http.route('/api/master_item', type='json', auth='none', methods=['POST'], csrf=False)
    def post_master_item(self, **kw):
        try:
            check_authorization()
            env = get_authenticated_env('mc')

            json_data = request.get_json_data()

            # company_id (opsional, payload level): batasi company tujuan. Default: semua company aktif
            companies, company_err = resolve_companies(env, json_data.get('company_id'))
            if company_err:
                return {'status': 'Failed', 'code': 400, 'message': company_err}
            if not companies:
                return {'status': 'Failed', 'code': 404, 'message': 'No active companies found.'}

            items = json_data.get('items', [])
            if isinstance(items, dict):
                items = [items]
            elif not isinstance(items, list):
                return {'code': 400, 'status': 'Failed', 'message': "'items' must be a list or object."}

            if not items:
                return {'code': 400, 'status': 'Failed', 'message': "'items' list is empty."}

            created = []
            updated = []
            failed = []

            # company_id per item (opsional) meng-override company_id payload.
            # item_target_ids[idx] = set company id tujuan untuk item ke-idx.
            item_target_ids = []
            base_companies = companies
            for data_item in items:
                item_companies, item_company_err = resolve_companies(
                    env, data_item.get('company_id'), default=base_companies)
                if item_company_err:
                    failed.append({
                        'data': data_item,
                        'company_id': data_item.get('company_id'),
                        'company_name': None,
                        'message': item_company_err,
                        'id': None,
                    })
                    item_target_ids.append(set())
                    continue
                item_target_ids.append(set(item_companies.ids))
                companies |= item_companies

            company_ids = companies.ids
 
            all_product_codes = [i['product_code'] for i in items if i.get('product_code')]
 
            existing_products_map: dict = {}
            if all_product_codes:
                recs = env['product.template'].sudo().with_context(active_test=False).search(
                    [('default_code', 'in', all_product_codes),
                     ('company_id', 'in', company_ids)],
                )
                for p in recs:
                    existing_products_map[(p.default_code, p.company_id.id)] = p
 
            cat_names = list({i['category_name'] for i in items if i.get('category_name')})
            category_cache: dict = {}
            if cat_names:
                cats = env['product.category'].sudo().search([('complete_name', 'in', cat_names)])
                category_cache = {c.complete_name: c.id for c in cats}
 
            pos_names: set = set()
            for i in items:
                raw = i.get('pos_categ_ids', i.get('pos_categ_id', []))
                for v in (raw if isinstance(raw, list) else [raw]):
                    if isinstance(v, str):
                        pos_names.add(v)
            pos_cache: dict = {}
            if pos_names:
                pos_cats = env['pos.category'].sudo().search([('name', 'in', list(pos_names))])
                pos_cache = {c.name: c.id for c in pos_cats}
 
            tax_names_all: set = set()
            for i in items:
                raw = i.get('taxes_names', i.get('taxes_name', []))
                for v in (raw if isinstance(raw, list) else [raw]):
                    if v:
                        tax_names_all.add(v)
            tax_cache: dict = {}
            if tax_names_all:
                taxes = env['account.tax'].sudo().search([
                    ('name', 'in', list(tax_names_all)),
                    '|', ('company_id', 'in', company_ids), ('company_id', '=', False)
                ])
                for t in taxes:
                    key = (t.name, t.company_id.id if t.company_id else None)
                    tax_cache.setdefault(key, t.id)
 
            uom_cache: dict = {}
 
            def resolve_uom(val):
                if isinstance(val, int):
                    return val
                if val in uom_cache:
                    return uom_cache[val]
                result = env['uom.uom'].get_uom_id_from_identifier(val)
                if not result:
                    raise ValueError(f"UOM '{val}' not found")
                uom_cache[val] = result
                return result
 
            def build_product_data(data_item, company_id, create_uid=None):
                active = data_item.get('active', True)
                if not isinstance(active, bool):
                    active = (
                        str(active).lower() not in ('false', '0', 'no')
                        if isinstance(active, str) else bool(active)
                    )
 
                gm_is_fixed_price = data_item.get('gm_is_fixed_price', False)
                if not isinstance(gm_is_fixed_price, bool):
                    gm_is_fixed_price = (
                        str(gm_is_fixed_price).lower() in ('true', '1', 'yes')
                        if isinstance(gm_is_fixed_price, str) else bool(gm_is_fixed_price)
                    )
 
                category_id = category_cache.get(data_item.get('category_name'), False)
 
                uom_id    = resolve_uom(data_item.get('uom_id', 1))
                uom_po_id = resolve_uom(data_item.get('uom_po_id', 1))
 
                pos_ids = []
                pos_raw = data_item.get('pos_categ_ids', data_item.get('pos_categ_id', []))
                for v in (pos_raw if isinstance(pos_raw, list) else [pos_raw]):
                    if isinstance(v, str) and v in pos_cache:
                        pos_ids.append(pos_cache[v])
                    elif isinstance(v, int):
                        pos_ids.append(v)
 
                tax_ids = []
                tax_raw = data_item.get('taxes_names', data_item.get('taxes_name', []))
                for v in (tax_raw if isinstance(tax_raw, list) else [tax_raw]):
                    if not v:
                        continue
                    tid = tax_cache.get((v, company_id)) or tax_cache.get((v, None))
                    if tid:
                        tax_ids.append(tid)
 
                cost = data_item.get('standard_price', data_item.get('cost', 0.0))
 
                data = {
                    'name':              data_item.get('product_name'),
                    'active':            active,
                    'default_code':      data_item.get('product_code'),
                    'detailed_type':     data_item.get('product_type', 'product'),
                    'invoice_policy':    data_item.get('invoice_policy', 'order'),
                    'create_date':       data_item.get('create_date'),
                    'list_price':        data_item.get('sales_price', 0.0),
                    'standard_price':    cost,
                    'uom_id':            uom_id,
                    'uom_po_id':         uom_po_id,
                    'pos_categ_ids':     [(6, 0, pos_ids)] if pos_ids else False,
                    'categ_id':          category_id,
                    'taxes_id':          [(6, 0, tax_ids)] if tax_ids else False,
                    'available_in_pos':  data_item.get('available_in_pos', True),
                    'image_1920':        data_item.get('image_1920'),
                    'barcode':           data_item.get('barcode'),
                    'vit_sub_div':       data_item.get('vit_sub_div'),
                    'vit_item_kel':      data_item.get('vit_item_kel'),
                    'vit_item_type':     data_item.get('vit_item_type'),
                    'brand':             data_item.get('vit_item_brand'),
                    'gm_sub_category':   data_item.get('gm_sub_category'),
                    'gm_class':          data_item.get('gm_class'),
                    'gm_manufacturer':   data_item.get('gm_manufacturer'),
                    'gm_is_fixed_price': gm_is_fixed_price,
                    'company_id':        company_id,
                }
                if 'old_item' in data_item:
                    old_item = data_item.get('old_item')
                    data['old_item'] = str(old_item).strip() if old_item not in (None, False, '') else False

                if create_uid is not None:
                    data['create_uid'] = create_uid
 
                return data
 
            for company in companies:
                to_create: list = []
                to_update: list = []

                for item_idx, data_item in enumerate(items):
                    if company.id not in item_target_ids[item_idx]:
                        continue
                    product_code = data_item.get('product_code')
                    if not product_code:
                        failed.append(_fail(data_item, company, 'Missing product_code'))
                        continue
 
                    try:
                        pdata = build_product_data(data_item, company.id)
                    except Exception as e:
                        failed.append(_fail(data_item, company, f'Error building data: {e}'))
                        continue
 
                    existing = existing_products_map.get((product_code, company.id))
                    if existing:
                        to_update.append((data_item, existing, pdata))
                    else:
                        to_create.append((data_item, pdata))
 
                # >>> FIX: kumpulkan template_id yang di-touch di company ini,
                # supaya bisa disinkronkan active-nya sekali di akhir.
                touched_tmpl_ids = []
 
                # ── CHUNK UPDATE ───────────────────────────────────────────
                for chunk_start in range(0, len(to_update), CHUNK_UPDATE):
                    chunk = to_update[chunk_start: chunk_start + CHUNK_UPDATE]
                    for data_item, existing, pdata in chunk:
                        sp = f'upd_{company.id}_{existing.id}'
                        try:
                            env.cr.execute(f'SAVEPOINT "{sp}"')
                            existing.with_context(force_uom_update=True).write(pdata)
                            env.cr.execute(f'RELEASE SAVEPOINT "{sp}"')
                            touched_tmpl_ids.append(existing.id)  # >>> FIX
                            updated.append({
                                'id':              existing.id,
                                'product_code':    existing.default_code,
                                'name':            existing.name,
                                'company_id':      company.id,
                                'company_name':    company.name,
                                'list_price':      existing.list_price,
                                'active':          existing.active,
                                'old_item':        existing.old_item,
                                'gm_is_fixed_price': existing.gm_is_fixed_price,
                                'uom_id':          existing.uom_id.id,
                                'uom_po_id':       existing.uom_po_id.id,
                                'action': 'archived' if not existing.active else 'updated',
                            })
                        except Exception as e:
                            _rollback(env, sp)
                            failed.append(_fail(data_item, company, f'Update error: {e}'))
 
                # ── CHUNK CREATE ───────────────────────────────────────────
                for chunk_start in range(0, len(to_create), CHUNK_CREATE):
                    chunk = to_create[chunk_start: chunk_start + CHUNK_CREATE]
                    sp = f'bulk_create_{company.id}_{chunk_start}'
                    try:
                        env.cr.execute(f'SAVEPOINT "{sp}"')
                        products = env['product.template'].sudo().create(
                            [pdata for _, pdata in chunk]
                        )
                        env.cr.execute(f'RELEASE SAVEPOINT "{sp}"')
                        touched_tmpl_ids.extend(products.ids)  # >>> FIX
                        for product, (data_item, _) in zip(products, chunk):
                            created.append(_created_row(product, company))
                    except Exception as bulk_err:
                        _rollback(env, sp)
                        _logger.warning(
                            'Bulk create failed for company=%s chunk=%s, falling back to single. err=%s',
                            company.id, chunk_start, bulk_err
                        )
                        for data_item, pdata in chunk:
                            code = pdata.get('default_code', 'x')
                            sp2 = f'single_create_{company.id}_{code}'
                            try:
                                env.cr.execute(f'SAVEPOINT "{sp2}"')
                                product = env['product.template'].sudo().create(pdata)
                                env.cr.execute(f'RELEASE SAVEPOINT "{sp2}"')
                                touched_tmpl_ids.append(product.id)  # >>> FIX
                                created.append(_created_row(product, company))
                            except Exception as e2:
                                _rollback(env, sp2)
                                failed.append(_fail(data_item, company, f'Create error: {e2}'))
 
                # >>> FIX: sinkronkan active product_product <- product_template
                # SEKALI per company (bulk SQL), setelah semua create/update selesai.
                # Ini menutup celah "reactivate template tidak ikut reaktivasi variant".
                if touched_tmpl_ids:
                    try:
                        bulk_sync_variant_active(env.cr, touched_tmpl_ids)
                    except Exception as sync_err:
                        _logger.error(
                            'Gagal sinkronisasi active variant untuk company=%s: %s',
                            company.id, sync_err, exc_info=True
                        )
                        # tidak menggagalkan seluruh request - hanya di-log,
                        # karena create/update produk utamanya sudah berhasil.
 
            env.cr.commit()
 
            total = len(created) + len(updated) + len(failed)
            return {
                'code':   200 if not failed else 207,
                'status': 'success' if not failed else 'partial_success',
                'total_items_received':       len(items),
                'total_companies_processed':  len(companies),
                'total_processed':            total,
                'created_count':              len(created),
                'updated_count':              len(updated),
                'failed_count':               len(failed),
                'created_items': created,
                'updated_items': updated,
                'failed_items':  failed,
            }
 
        except Exception as e:
            try:
                request.env.cr.rollback()
            except Exception:
                pass
            _logger.error('Failed to process master_item: %s', e, exc_info=True)
            return {
                'status':  'Failed',
                'code':    500,
                'message': f'Failed to process items: {e}',
            }
 
 
# ── Small helpers (module-level to avoid closure overhead in loops) ──────────
 
def _fail(data_item, company, message):
    return {
        'data':         data_item,
        'company_id':   company.id,
        'company_name': company.name,
        'message':      message,
        'id':           None,
    }
 
 
def _created_row(product, company):
    return {
        'id':              product.id,
        'product_code':    product.default_code,
        'name':            product.name,
        'company_id':      company.id,
        'company_name':    company.name,
        'list_price':      product.list_price,
        'active':          product.active,
        'old_item':        product.old_item,
        'gm_is_fixed_price': product.gm_is_fixed_price,
        'action':          'created',
    }
 
 
def _rollback(env, sp):
    try:
        env.cr.execute(f'ROLLBACK TO SAVEPOINT "{sp}"')
    except Exception:
        pass


# =========================================================
# MASTER PRICELIST API
# =========================================================
class POSTMasterPricelist(http.Controller):
 
    @http.route('/api/master_pricelist', type='json', auth='none', methods=['POST'], csrf=False)
    def post_pricelist(self, **kw):
 
        # --------------------------------------------------
        # AUTH
        # --------------------------------------------------
        try:
            check_authorization()
            env = get_authenticated_env('mc')
        except Exception as e:
            return {'code': 401, 'status': 'Failed', 'message': str(e)}
 
        start_total = time.time()
        _logger.info("START pricelist API (optimized v2)")
 
        try:
            Pricelist     = env['product.pricelist']
            PricelistItem = env['product.pricelist.item']
            Product       = env['product.product']
            Currency      = env['res.currency']
            Company       = env['res.company']
 
            data  = request.get_json_data()
            items = data.get('items', [])
            if not isinstance(items, list):
                items = [items]
            if not items:
                return {'code': 200, 'status': 'success', 'message': 'No items'}
 
            # company_id (opsional, payload level): batasi company tujuan. Default: semua company aktif
            companies, company_err = resolve_companies(env, data.get('company_id'))
            if company_err:
                return {'code': 400, 'status': 'Failed', 'message': company_err}
 
            # company_id per item (opsional) meng-override company_id payload
            base_companies      = companies
            item_companies_list = []   # index sejajar dengan items
            item_company_errors = []
            for it in items:
                it_companies, it_err = resolve_companies(env, it.get('company_id'), default=base_companies)
                if it_err:
                    item_company_errors.append({
                        'product_code': it.get('product_code'),
                        'company_id':   it.get('company_id'),
                        'company_name': None,
                        'message':      it_err,
                    })
                    item_companies_list.append(Company.browse())
                    continue
                item_companies_list.append(it_companies)
                companies |= it_companies
 
            company_by_id  = {c.id: c for c in companies}
            company_ids    = companies.ids
 
            # -----------------------------------------------
            # LANGKAH 1: Kumpulkan nilai unik dari payload
            # -----------------------------------------------
            all_product_codes = set()
            all_currency_ids  = set()
            all_gm_codes      = set()
 
            for it in items:
                if it.get('product_code'):
                    all_product_codes.add(it['product_code'])
                for price in it.get('prices', []):
                    if price.get('gm_code'):
                        all_gm_codes.add(price['gm_code'])
                    if price.get('currency_id'):
                        all_currency_ids.add(price['currency_id'])
 
            if not all_gm_codes:
                return {'code': 400, 'status': 'Failed',
                        'message': 'No gm_code provided for pricelist in any item.'}
 
            # -----------------------------------------------
            # LANGKAH 2: Preload produk
            # (filter company agar sesuai kebutuhan multi-company)
            # -----------------------------------------------
            # product_map: (product_code, company_id) -> product_tmpl_id
            # Untuk produk dengan company_id=False juga disimpan sebagai fallback
            product_map = {}
            codes_list  = list(all_product_codes)
 
            for i in range(0, len(codes_list), PRODUCT_SEARCH_CHUNK):
                chunk    = codes_list[i:i + PRODUCT_SEARCH_CHUNK]
                products = Product.sudo().search([
                    ('default_code', 'in', chunk),
                    '|',
                    ('company_id', 'in', company_ids),
                    ('company_id', '=', False)
                ])
                for p in products:
                    cid = p.company_id.id or False
                    product_map[(p.default_code, cid)] = p.product_tmpl_id.id
 
            def get_tmpl_id(product_code, company_id):
                """Cari tmpl_id: prioritas company spesifik, fallback ke global (False)."""
                return (
                    product_map.get((product_code, company_id))
                    or product_map.get((product_code, False))
                )
 
            _logger.info(f"product_map entries: {len(product_map)}")
 
            # -----------------------------------------------
            # LANGKAH 3: Preload pricelist berdasarkan gm_code
            # -----------------------------------------------
            existing_pl_map = {}  # (gm_code, company_id) -> pricelist record
            existing_pl_recs = Pricelist.sudo().search([
                ('gm_code', 'in', list(all_gm_codes)),
                ('company_id', 'in', company_ids)
            ])
            for pl in existing_pl_recs:
                existing_pl_map[(pl.gm_code, pl.company_id.id)] = pl
 
            _logger.info(f"Existing pricelists found: {len(existing_pl_map)}")
 
            # -----------------------------------------------
            # LANGKAH 4: Validasi currency
            # -----------------------------------------------
            valid_currencies = set(
                Currency.sudo().browse(list(all_currency_ids))
                .filtered('active').ids
            )
 
            # -----------------------------------------------
            # LANGKAH 5: Bangun pricelist_data
            # group by (gm_code, company_id)
            # -----------------------------------------------
            pricelist_data  = {}   # (gm_code, cid) -> dict
            stats_not_found = {}
 
            for it_idx, it in enumerate(items):
                product_code = it.get('product_code')
                if not product_code:
                    continue
                prices = it.get('prices', [])
                if not prices:
                    continue
 
                quantity   = it.get('quantity', 1)
                date_start = parse_date(it.get('date_start'))
                date_end   = parse_date(it.get('date_end'))
 
                # Skip jika tanggal tidak valid
                if date_start and date_end and date_start > date_end:
                    continue
 
                for price in prices:
                    gm_code     = price.get('gm_code')
                    currency_id = price.get('currency_id')
                    pl_name     = price.get('pricelist_name') or gm_code
 
                    if not gm_code or not currency_id or currency_id not in valid_currencies:
                        continue
 
                    line_vals = {
                        'applied_on':    price.get('conditions', '1_product'),
                        'compute_price': price.get('compute_price', 'fixed'),
                        'fixed_price':   price.get('fixed_price', 0.0),
                        'percent_price': price.get('percent_price', 0.0),
                        'min_quantity':  quantity,
                        'date_start':    date_start,
                        'date_end':      date_end,
                        'price_discount':   price.get('price_discount', 0.0),
                        'price_surcharge':  price.get('price_surcharge', 0.0),
                        'price_round':      price.get('price_round', 0.0),
                        'price_min_margin': price.get('price_min_margin', 0.0),
                        'price_max_margin': price.get('price_max_margin', 0.0),
                    }
 
                    for company in item_companies_list[it_idx]:
                        tmpl_id = get_tmpl_id(product_code, company.id)
                        if not tmpl_id:
                            key_nf = (product_code, company.id)
                            stats_not_found[key_nf] = stats_not_found.get(key_nf, 0) + 1
                            continue
 
                        key = (gm_code, company.id)
                        if key not in pricelist_data:
                            pricelist_data[key] = {
                                'company_id':   company.id,
                                'company_name': company.name,
                                'currency_id':  currency_id,
                                'name':         pl_name,
                                'gm_code':      gm_code,
                                'active':       price.get('active', True),
                                'line_vals_map': {}   # tmpl_id -> line_vals
                            }
 
                        # Update header jika ada perubahan
                        pricelist_data[key]['currency_id'] = currency_id
                        pricelist_data[key]['name']        = pl_name
                        if price.get('active') is not None:
                            pricelist_data[key]['active']  = price['active']
 
                        # Simpan line_vals per tmpl_id (timpa jika duplikat)
                        pricelist_data[key]['line_vals_map'][tmpl_id] = line_vals
 
            if stats_not_found:
                for (code, cid), cnt in list(stats_not_found.items())[:10]:
                    _logger.warning(f"Product not found: code={code} company={cid} ({cnt}x)")
 
            total_pairs = sum(len(d['line_vals_map']) for d in pricelist_data.values())
            _logger.info(f"Pricelist groups: {len(pricelist_data)}, total product pairs: {total_pairs}")
 
            # -----------------------------------------------
            # LANGKAH 6: Preload SEMUA existing lines sekaligus
            # (bukan per-pricelist di dalam loop — ini optimasi utama)
            # -----------------------------------------------
            all_pl_ids = list({
                pl.id
                for pl in existing_pl_map.values()
                if (pl.gm_code, pl.company_id.id) in pricelist_data
            })
 
            # global_line_map: (pricelist_id, tmpl_id) -> line dict
            global_line_map = {}
            if all_pl_ids:
                # Ambil semua tmpl_id yang relevan
                all_relevant_tmpl_ids = set()
                for d in pricelist_data.values():
                    all_relevant_tmpl_ids.update(d['line_vals_map'].keys())
 
                # Proses dalam chunk agar tidak query terlalu besar
                tmpl_ids_list = list(all_relevant_tmpl_ids)
                FIELDS = ['id', 'pricelist_id', 'product_tmpl_id',
                          'fixed_price', 'percent_price', 'compute_price',
                          'min_quantity', 'date_start', 'date_end', 'applied_on',
                          'price_discount', 'price_surcharge', 'price_round',
                          'price_min_margin', 'price_max_margin']
 
                for i in range(0, len(tmpl_ids_list), PRODUCT_SEARCH_CHUNK):
                    chunk_tmpl = tmpl_ids_list[i:i + PRODUCT_SEARCH_CHUNK]
                    lines = PricelistItem.sudo().search_read(
                        [
                            ('pricelist_id', 'in', all_pl_ids),
                            ('product_tmpl_id', 'in', chunk_tmpl)
                        ],
                        fields=FIELDS
                    )
                    for line in lines:
                        pl_id   = line['pricelist_id'][0]
                        tmpl_id = line['product_tmpl_id'][0]
                        global_line_map[(pl_id, tmpl_id)] = line
 
            _logger.info(f"Existing lines preloaded: {len(global_line_map)}")
 
            # -----------------------------------------------
            # LANGKAH 7: Proses setiap pricelist
            # -----------------------------------------------
            COMPARE_FIELDS = [
                'fixed_price', 'percent_price', 'compute_price',
                'min_quantity', 'date_start', 'date_end', 'applied_on',
                'price_discount', 'price_surcharge', 'price_round',
                'price_min_margin', 'price_max_margin'
            ]
 
            created_pl = []
            updated_pl = []
            failed_pl  = list(item_company_errors)
 
            for (gm_code, company_id), data_pl in pricelist_data.items():
                start_pl = time.time()
                _logger.info(f"[{gm_code}] company {company_id} "
                             f"({len(data_pl['line_vals_map'])} lines)")
                try:
                    # --- Upsert pricelist header ---
                    pl_rec = existing_pl_map.get((gm_code, company_id))
                    if not pl_rec:
                        pl_rec = Pricelist.sudo().create({
                            'name':        data_pl['name'],
                            'gm_code':     gm_code,
                            'currency_id': data_pl['currency_id'],
                            'company_id':  company_id,
                            'active':      data_pl['active'],
                        })
                        existing_pl_map[(gm_code, company_id)] = pl_rec
                        created_pl.append({
                            'id':         pl_rec.id,
                            'gm_code':    gm_code,
                            'name':       data_pl['name'],
                            'company_id': company_id
                        })
                    else:
                        header_vals = {}
                        if pl_rec.currency_id.id != data_pl['currency_id']:
                            header_vals['currency_id'] = data_pl['currency_id']
                        if pl_rec.name != data_pl['name']:
                            header_vals['name'] = data_pl['name']
                        if pl_rec.active != data_pl['active']:
                            header_vals['active'] = data_pl['active']
                        if header_vals:
                            pl_rec.write(header_vals)
                        updated_pl.append({
                            'id':         pl_rec.id,
                            'gm_code':    gm_code,
                            'name':       pl_rec.name,
                            'company_id': company_id
                        })
 
                    # --- Pisahkan create vs update menggunakan global_line_map ---
                    to_create = []
                    to_update = []  # list of dict untuk bulk_update
 
                    for tmpl_id, vals in data_pl['line_vals_map'].items():
                        existing_line = global_line_map.get((pl_rec.id, tmpl_id))
                        if existing_line:
                            # Cek apakah ada field yang berubah
                            changed = any(
                                existing_line.get(f) != vals.get(f)
                                for f in COMPARE_FIELDS
                            )
                            if changed:
                                to_update.append({
                                    'line_id': existing_line['id'],
                                    **vals
                                })
                        else:
                            to_create.append({
                                'pricelist_id':    pl_rec.id,
                                'product_tmpl_id': tmpl_id,
                                **vals
                            })
 
                    _logger.info(f"  to_create={len(to_create)}, to_update={len(to_update)}")
 
                    # --- Batch CREATE lines ---
                    for i in range(0, len(to_create), LINE_CREATE_CHUNK):
                        chunk = to_create[i:i + LINE_CREATE_CHUNK]
                        if chunk:
                            PricelistItem.sudo().create(chunk)
 
                    # --- Bulk UPDATE lines (satu query untuk semua chunk) ---
                    for i in range(0, len(to_update), LINE_UPDATE_CHUNK):
                        chunk = to_update[i:i + LINE_UPDATE_CHUNK]
                        if chunk:
                            bulk_update_pricelist_lines(request.env.cr, chunk)
                            # Invalidate cache ORM untuk line yang diupdate
                            line_ids = [u['line_id'] for u in chunk]
                            PricelistItem.sudo().browse(line_ids).invalidate_recordset()
 
                    # Commit sekali per pricelist (bukan per chunk)
                    request.env.cr.commit()
                    _logger.info(f"  Done in {time.time() - start_pl:.2f}s")
 
                except Exception as e:
                    _logger.error(
                        f"Error pricelist {gm_code} company {company_id}: {e}",
                        exc_info=True
                    )
                    failed_pl.append({
                        'gm_code':    gm_code,
                        'company_id': company_id,
                        'message':    str(e)
                    })
                    request.env.cr.rollback()
 
            # Final commit
            request.env.cr.commit()
 
            total_time = time.time() - start_total
            _logger.info(
                f"pricelist done in {total_time:.2f}s | "
                f"created={len(created_pl)} | updated={len(updated_pl)} | "
                f"failed={len(failed_pl)}"
            )
 
            return {
                'code':   200 if not failed_pl else 207,
                'status': 'success' if not failed_pl else 'partial_success',
                'total_companies_processed':  len(companies),
                'total_created_pricelists':   len(created_pl),
                'total_updated_pricelists':   len(updated_pl),
                'total_failed_pricelists':    len(failed_pl),
                'created_pricelists':         created_pl,
                'updated_pricelists':         updated_pl,
                'failed_pricelists':          failed_pl,
                'timing_seconds':             round(total_time, 3),
                'avg_ms_per_pair': round((total_time / total_pairs * 1000), 2) if total_pairs else 0
            }
 
        except Exception as e:
            try:
                request.env.cr.rollback()
            except Exception:
                pass
            _logger.error(f"Fatal error in pricelist API: {e}", exc_info=True)
            return {'code': 500, 'status': 'Failed', 'message': str(e)}
        
class POSTMasterUoM(http.Controller):
    @http.route('/api/master_uom', type='json', auth='none', methods=['POST'], csrf=False)
    def post_master_uom(self, **kw):
        try:
            # 🔐 Autentikasi
            config = request.env['setting.config'].sudo().search(
                [('vit_config_server', '=', 'mc')], limit=1
            )
            if not config:
                return {
                    'status': 'Failed',
                    'code': 500,
                    'message': 'Configuration not found.'
                }

            uid = request.session.authenticate(
                request.session.db,
                config.vit_config_username,
                config.vit_config_password_api
            )
            if not uid:
                return {
                    'status': 'Failed',
                    'code': 401,
                    'message': 'Authentication failed.'
                }

            env = request.env(user=request.env.ref('base.user_admin').id)
            
            # company_id (opsional, payload level): batasi company tujuan. Default: semua company aktif
            companies, company_err = resolve_companies(env, (request.get_json_data() or {}).get('company_id'))
            if company_err:
                return {'status': "Failed", 'code': 400, 'message': company_err}
            if not companies:
                return {
                    'status': "Failed", 
                    'code': 404, 
                    'message': "No active companies found."
                }

            json_data = request.get_json_data()
            items = json_data.get('items')

            # ✅ Bisa single dict atau list
            if isinstance(items, dict):
                items = [items]
            elif items is None and isinstance(json_data, dict):
                items = [json_data]
            elif not isinstance(items, list):
                return {
                    'status': 'Failed',
                    'code': 400,
                    'message': "'items' must be a list or object."
                }

            created = []  # To store successfully created UoMs
            updated = []  # To store successfully updated UoMs
            failed = []   # To store failed UoMs

            # Process each item
            for data_item in items:
                try:
                    name = data_item.get('name')
                    uom_type = data_item.get('uom_type')
                    category_id = data_item.get('category_id')

                    if not name or not uom_type or not category_id:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': "Missing required field: name, uom_type, or category_id",
                            'id': None
                        })
                        continue

                    # Loop through all companies
                    # company_id per item (opsional) meng-override company_id payload
                    item_companies, item_company_err = resolve_companies(env, data_item.get('company_id'), default=companies)
                    if item_company_err:
                        failed.append({
                            'data': data_item,
                            'company_id': data_item.get('company_id'),
                            'company_name': None,
                            'message': item_company_err,
                            'id': None
                        })
                        continue

                    for company in item_companies:
                        try:
                            # Cek apakah UoM sudah ada berdasarkan name & category_id per company
                            existing = env['uom.uom'].sudo().search([
                                ('name', '=', name),
                                ('category_id', '=', category_id),
                                '|',
                                ('company_id', '=', company.id),
                                ('company_id', '=', False)
                            ], limit=1)
                            
                            uom_data = {
                                'name': name,
                                'uom_type': uom_type,
                                'category_id': category_id,
                                'rounding': data_item.get('rounding', 1.0),
                                'ratio': data_item.get('ratio', 1.0),
                                'active': data_item.get('active', True),
                                'factor': data_item.get('factor', 1.0),
                                'factor_inv': data_item.get('factor_inv', 1.0),
                                'company_id': company.id,
                            }

                            if existing:
                                # Update existing UoM
                                existing.write(uom_data)
                                updated.append({
                                    'id': existing.id,
                                    'name': existing.name,
                                    'uom_type': existing.uom_type,
                                    'category_id': existing.category_id.id,
                                    'category': existing.category_id.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'action': 'updated'
                                })
                            else:
                                # Create new UoM
                                uom = env['uom.uom'].sudo().create(uom_data)
                                created.append({
                                    'id': uom.id,
                                    'name': uom.name,
                                    'uom_type': uom.uom_type,
                                    'category_id': uom.category_id.id,
                                    'category': uom.category_id.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'action': 'created'
                                })

                        except Exception as e:
                            failed.append({
                                'data': data_item,
                                'company_id': company.id,
                                'company_name': company.name,
                                'message': f"Error: {str(e)}",
                                'id': None
                            })

                except Exception as e:
                    failed.append({
                        'data': data_item,
                        'company_id': None,
                        'company_name': None,
                        'message': f"Error: {str(e)}",
                        'id': None
                    })

            # Return response
            return {
                'code': 200,
                'status': 'success',
                'total_companies_processed': len(companies),
                'created_uoms': created,
                'updated_uoms': updated,
                'failed_uoms': failed
            }

        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process UoMs: {str(e)}")
            return {
                'status': 'Failed',
                'code': 500,
                'message': f"Failed to process UoMs: {str(e)}"
            }
class POSTCustomerGroup(http.Controller):
    @http.route('/api/master_customer_group', type='json', auth='none', methods=['POST'], csrf=False)
    def post_customer_group(self, **kw):
        """
        POST Customer Group
        JSON Body:
        {
            "items": [
                {
                    "group_name": "Group A",
                    "pricelist_id": 1
                }
            ]
        }
        """
        try:
            # Check if customer group pricelist is enabled
            if not is_customer_group_pricelist_enabled():
                return {
                    'status': 'Failed',
                    'code': 403,
                    'message': 'Customer Group Pricelist feature is not enabled. Please enable it in POS Settings.'
                }

            # Authentication
            config = request.env['setting.config'].sudo().search([('vit_config_server', '=', 'mc')], limit=1)
            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}
            
            uid = request.session.authenticate(request.session.db, config.vit_config_username, config.vit_config_password_api)
            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}

            env = request.env(user=request.env.ref('base.user_admin').id)
            
            # company_id (opsional, payload level): batasi company tujuan. Default: semua company aktif
            companies, company_err = resolve_companies(env, (request.get_json_data() or {}).get('company_id'))
            if company_err:
                return {'status': "Failed", 'code': 400, 'message': company_err}
            if not companies:
                return {
                    'status': "Failed", 
                    'code': 404, 
                    'message': "No active companies found."
                }

            json_data = request.get_json_data()
            items = json_data.get('items', [])
            if not isinstance(items, list):
                items = [json_data]

            created = []  # To store successfully created groups
            updated = []  # To store successfully updated groups
            failed = []   # To store failed groups

            # Process each item
            for data_item in items:
                try:
                    group_name = data_item.get('group_name')
                    pricelist_id = data_item.get('pricelist_id')

                    if not group_name:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': "Missing group_name",
                            'id': None
                        })
                        continue

                    if not pricelist_id:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': "Missing pricelist_id",
                            'id': None
                        })
                        continue

                    # Validate pricelist exists
                    pricelist = env['product.pricelist'].sudo().browse(pricelist_id)
                    if not pricelist.exists():
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': f"Pricelist ID {pricelist_id} not found",
                            'id': None
                        })
                        continue

                    # Loop through all companies
                    # company_id per item (opsional) meng-override company_id payload
                    item_companies, item_company_err = resolve_companies(env, data_item.get('company_id'), default=companies)
                    if item_company_err:
                        failed.append({
                            'data': data_item,
                            'company_id': data_item.get('company_id'),
                            'company_name': None,
                            'message': item_company_err,
                            'id': None
                        })
                        continue

                    for company in item_companies:
                        try:
                            # Check if customer group exists by name and company
                            existing = env['customer.group'].sudo().search([
                                ('vit_group_name', '=', group_name),
                                '|',
                                ('company_id', '=', company.id),
                                ('company_id', '=', False)
                            ], limit=1)
                            
                            group_data = {
                                'vit_group_name': group_name,
                                'vit_pricelist_id': pricelist_id,
                                'company_id': company.id,
                            }

                            if existing:
                                # Update existing customer group
                                existing.write(group_data)
                                updated.append({
                                    'id': existing.id,
                                    'group_name': existing.vit_group_name,
                                    'pricelist_id': existing.vit_pricelist_id.id,
                                    'pricelist_name': existing.vit_pricelist_id.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'action': 'updated'
                                })
                            else:
                                # Create new customer group
                                group_data['create_uid'] = uid
                                group = env['customer.group'].sudo().create(group_data)
                                created.append({
                                    'id': group.id,
                                    'group_name': group.vit_group_name,
                                    'pricelist_id': group.vit_pricelist_id.id,
                                    'pricelist_name': group.vit_pricelist_id.name,
                                    'company_id': company.id,
                                    'company_name': company.name,
                                    'action': 'created'
                                })

                        except Exception as e:
                            failed.append({
                                'data': data_item,
                                'company_id': company.id,
                                'company_name': company.name,
                                'message': f"Error: {str(e)}",
                                'id': None
                            })

                except Exception as e:
                    failed.append({
                        'data': data_item,
                        'company_id': None,
                        'company_name': None,
                        'message': f"Error: {str(e)}",
                        'id': None
                    })

            # Return response
            return {
                'code': 200,
                'status': 'success',
                'total_companies_processed': len(companies),
                'created_groups': created,
                'updated_groups': updated,
                'failed_groups': failed
            }

        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process customer groups: {str(e)}")
            return {
                'status': 'Failed',
                'code': 500,
                'message': f"Failed to process customer groups: {str(e)}"
            }


# ==================== MASTER CUSTOMER API (UPDATED) ====================

import logging
from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)


def is_customer_group_pricelist_enabled():
    """Check if vit_cust_group_pricelist is enabled"""
    try:
        config = request.env['ir.config_parameter'].sudo()
        return config.get_param('pos.vit_cust_group_pricelist') == 'True'
    except Exception as e:
        _logger.error(f"Error checking customer group pricelist config: {str(e)}")
        return False


class POSTMasterCustomer(http.Controller):
    @http.route('/api/master_customer', type='json', auth='none', methods=['POST'], csrf=False)
    def post_master_customer(self, **kw):
        try:
            check_authorization()
            env = get_authenticated_env('mc')

            companies = env['res.company'].sudo().search([('active', '=', True)])
            if not companies:
                return {'status': 'Failed', 'code': 404, 'message': 'No active companies found.'}

            group_pricelist_enabled = is_customer_group_pricelist_enabled()

            json_data = request.get_json_data()
            items = json_data.get('items', [])

            if isinstance(items, dict):
                items = [items]
            elif not isinstance(items, list):
                return {'status': 'Failed', 'code': 400, 'message': "'items' must be a list or object."}

            created = []
            updated = []
            failed = []

            VALID_BP_TYPES = ['vendor', 'customer']

            for data_item in items:
                try:
                    customer_code = data_item.get('customer_code')
                    if not customer_code:
                        failed.append({
                            'data': data_item,
                            'company_id': None,
                            'company_name': None,
                            'message': 'Missing customer_code',
                            'id': None
                        })
                        continue

                    # Validate company (REQUIRED): company_id (prioritas) atau company_name
                    company, company_err = resolve_single_company(
                        env, data_item.get('company_id'), data_item.get('company_name'))
                    if company_err:
                        failed.append({
                            'customer_code': customer_code,
                            'company_id': data_item.get('company_id'),
                            'company_name': data_item.get('company_name'),
                            'message': company_err,
                            'id': None
                        })
                        continue
                    company_name = company.name

                    # Validasi gm_bp_type
                    gm_bp_type = data_item.get('gm_bp_type', 'customer')
                    if gm_bp_type not in VALID_BP_TYPES:
                        failed.append({
                            'customer_code': customer_code,
                            'company_id': company.id,
                            'company_name': company_name,
                            'message': f"Invalid gm_bp_type '{gm_bp_type}'. Must be one of: {VALID_BP_TYPES}",
                            'id': None
                        })
                        continue

                    # Validasi gm_bp_tax (OPTIONAL)
                    gm_bp_tax_name = data_item.get('gm_bp_tax')
                    bp_tax = None
                    if gm_bp_tax_name:
                        bp_tax = env['account.tax'].sudo().search([
                            ('name', '=', gm_bp_tax_name),
                            ('company_id', '=', company.id)
                        ], limit=1)
                        if not bp_tax:
                            failed.append({
                                'customer_code': customer_code,
                                'company_id': company.id,
                                'company_name': company_name,
                                'message': f"Tax '{gm_bp_tax_name}' not found for company '{company_name}'",
                                'id': None
                            })
                            continue

                    # Validate customer group if enabled
                    if group_pricelist_enabled:
                        vit_customer_group = data_item.get('vit_customer_group')
                        if not vit_customer_group:
                            failed.append({
                                'customer_code': customer_code,
                                'company_id': company.id,
                                'company_name': company_name,
                                'message': 'vit_customer_group is required when Customer Group Pricelist is enabled',
                                'id': None
                            })
                            continue

                        customer_group_check = env['customer.group'].sudo().search([
                            ('id', '=', vit_customer_group),
                            '|', ('company_id', '=', company.id), ('company_id', '=', False)
                        ], limit=1)
                        if not customer_group_check:
                            failed.append({
                                'customer_code': customer_code,
                                'company_id': company.id,
                                'company_name': company_name,
                                'message': f"Customer group ID {vit_customer_group} not found for company '{company_name}'",
                                'id': None
                            })
                            continue

                    # IS_INTEGRATED boolean validation
                    is_integrated = data_item.get('is_integrated', False)
                    if not isinstance(is_integrated, bool):
                        if isinstance(is_integrated, str):
                            is_integrated = is_integrated.lower() in ['true', '1', 'yes']
                        else:
                            is_integrated = bool(is_integrated)

                    active = data_item.get('active', True)
                    if not isinstance(active, bool):
                        if isinstance(active, str):
                            active = active.lower() not in ['false', '0', 'no']
                        else:
                            active = bool(active)

                    # Resolve pricelist for this company
                    pricelist_raw = data_item.get('property_product_pricelist')
                    resolved_pricelist_id = None
                    if pricelist_raw:
                        try:
                            pricelist_id_int = int(pricelist_raw)
                            pricelist_domain = [
                                ('id', '=', pricelist_id_int),
                                ('company_id', '=', company.id)
                            ]
                        except (ValueError, TypeError):
                            pricelist_domain = [
                                ('name', '=', pricelist_raw),
                                ('company_id', '=', company.id)
                            ]

                        pricelist = env['product.pricelist'].sudo().search(
                            pricelist_domain, limit=1
                        )
                        if not pricelist:
                            failed.append({
                                'customer_code': customer_code,
                                'company_id': company.id,
                                'company_name': company_name,
                                'message': f"Pricelist '{pricelist_raw}' not found for company '{company_name}'",
                                'id': None
                            })
                            continue

                        resolved_pricelist_id = pricelist.id

                    # Check existing customer
                    existing = env['res.partner'].sudo().search([
                        ('customer_code', '=', customer_code),
                        ('company_id', '=', company.id),
                        '|',
                        ('active', '=', True),
                        ('active', '=', False),
                    ], limit=1)

                    customer_vals = {
                        'name': data_item.get('name'),
                        'customer_code': customer_code,
                        'street': data_item.get('street'),
                        'street2': data_item.get('street2'),
                        'city': data_item.get('city'),
                        'zip': data_item.get('zip'),
                        'phone': data_item.get('phone'),
                        'email': data_item.get('email'),
                        'mobile': data_item.get('mobile'),
                        'website': data_item.get('website'),
                        'gm_bp_type': gm_bp_type,
                        'gm_bp_tax': bp_tax.id if bp_tax else False,
                        'is_integrated': is_integrated,
                        'vat': data_item.get('tax_id'),
                        'l10n_id_pkp': data_item.get('l10n_id_pkp', False),
                        'company_id': company.id,
                        'active': active,
                    }

                    if 'allow_integrated_override' in data_item:
                        customer_vals['allow_integrated_override'] = data_item['allow_integrated_override']

                    if resolved_pricelist_id:
                        customer_vals['property_product_pricelist'] = resolved_pricelist_id

                    if group_pricelist_enabled and 'vit_customer_group' in data_item:
                        customer_vals['vit_customer_group'] = data_item['vit_customer_group']

                    if existing:
                        existing.write(customer_vals)
                        updated.append({
                            'id': existing.id,
                            'customer_code': existing.customer_code,
                            'name': existing.name,
                            'email': existing.email,
                            'company_id': company.id,
                            'company_name': company_name,
                            'gm_bp_type': existing.gm_bp_type,
                            'gm_bp_tax': existing.gm_bp_tax.name if existing.gm_bp_tax else None,
                            'is_integrated': existing.is_integrated,
                            'active': existing.active,
                            'action': 'archived' if not existing.active else 'updated'
                        })
                    else:
                        customer_vals['create_uid'] = env.uid
                        customer = env['res.partner'].sudo().create(customer_vals)
                        created.append({
                            'id': customer.id,
                            'customer_code': customer.customer_code,
                            'name': customer.name,
                            'email': customer.email,
                            'company_id': company.id,
                            'company_name': company_name,
                            'gm_bp_type': customer.gm_bp_type,
                            'gm_bp_tax': customer.gm_bp_tax.name if customer.gm_bp_tax else None,
                            'is_integrated': customer.is_integrated,
                            'action': 'created'
                        })

                except Exception as e:
                    failed.append({
                        'customer_code': data_item.get('customer_code'),
                        'company_id': None,
                        'company_name': data_item.get('company_name'),
                        'message': f"Error: {str(e)}",
                        'id': None
                    })

            return {
                'code': 200 if not failed else 207,
                'status': 'success' if not failed else 'partial_success',
                'created_customers': created,
                'updated_customers': updated,
                'failed_customers': failed
            }

        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process customers: {str(e)}")
            return {'status': 'Failed', 'code': 500, 'message': f"Failed to process customers: {str(e)}"}

class MasterCustomerPATCH(http.Controller):
    @http.route(['/api/master_customer'], type='json', auth='none', methods=['PATCH'], csrf=False)
    def update_master_customer(self, **kwargs):
        try:
            # Authentication
            config = request.env['setting.config'].sudo().search(
                [('vit_config_server', '=', 'mc')], limit=1
            )
            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}

            uid = request.session.authenticate(
                request.session.db,
                config.vit_config_username,
                config.vit_config_password_api
            )
            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}

            # Check if customer group pricelist is enabled
            group_pricelist_enabled = is_customer_group_pricelist_enabled()

            json_data = request.get_json_data()
            items = json_data.get('items')

            if isinstance(items, dict):
                items = [items]
            elif not isinstance(items, list):
                return {'status': 'Failed', 'code': 400, 'message': "'items' must be a list or object."}

            updated, errors = [], []

            for data in items:
                try:
                    customer_code = data.get('customer_code')
                    if not customer_code:
                        errors.append({'customer_code': None, 'message': "Missing customer_code"})
                        continue

                    # ✅ Validate company (REQUIRED): company_id (prioritas) atau company_name
                    company, company_err = resolve_single_company(
                        request.env, data.get('company_id'), data.get('company_name'))
                    if company_err:
                        errors.append({
                            'customer_code': customer_code,
                            'message': company_err
                        })
                        continue
                    company_name = company.name

                    # ✅ Validate vit_customer_group if group pricelist is enabled
                    if group_pricelist_enabled and 'vit_customer_group' in data:
                        vit_customer_group = data.get('vit_customer_group')
                        if vit_customer_group:
                            # Validate customer group exists
                            customer_group = request.env['customer.group'].sudo().search([
                                ('id', '=', vit_customer_group),
                                '|', ('company_id', '=', company.id), ('company_id', '=', False)
                            ], limit=1)
                            if not customer_group:
                                errors.append({
                                    'customer_code': customer_code,
                                    'message': f"Customer group ID {vit_customer_group} not found for company '{company_name}'"
                                })
                                continue

                    # Search customer with customer_code and company_id
                    master_customer = request.env['res.partner'].sudo().search([
                        ('customer_code', '=', customer_code),
                        ('company_id', '=', company.id)
                    ], limit=1)
                    
                    if not master_customer:
                        errors.append({
                            'customer_code': customer_code,
                            'message': f"Customer not found for company '{company_name}'"
                        })
                        continue

                    # Prepare update data
                    update_data = {
                        'name': data.get('name'),
                        'street': data.get('street'),
                        'email': data.get('email'),
                        'mobile': data.get('mobile'),
                        'website': data.get('website'),
                        'write_uid': uid,
                    }

                    # Add property_product_pricelist if provided
                    if 'property_product_pricelist' in data:
                        pricelist_id = data['property_product_pricelist']
                        if pricelist_id:
                            # Validate pricelist exists and belongs to the same company
                            pricelist = request.env['product.pricelist'].sudo().search([
                                ('id', '=', pricelist_id),
                                ('company_id', '=', company.id)
                            ], limit=1)
                            if pricelist:
                                update_data['property_product_pricelist'] = pricelist_id
                            else:
                                errors.append({
                                    'customer_code': customer_code,
                                    'message': f"Pricelist ID {pricelist_id} not found for company '{company_name}'"
                                })
                                continue
                        else:
                            update_data['property_product_pricelist'] = False

                    # Add vit_customer_group if provided and enabled
                    if group_pricelist_enabled and 'vit_customer_group' in data:
                        vit_customer_group = data['vit_customer_group']
                        if vit_customer_group:
                            update_data['vit_customer_group'] = vit_customer_group
                        else:
                            update_data['vit_customer_group'] = False

                    # Remove None values
                    update_data = {
                        key: val for key, val in update_data.items() if val is not None
                    }

                    master_customer.sudo().write(update_data)

                    updated.append({
                        'id': master_customer.id,
                        'customer_code': master_customer.customer_code,
                        'name': master_customer.name,
                        'company_id': master_customer.company_id.id if master_customer.company_id else None,
                        'company_name': master_customer.company_id.name if master_customer.company_id else None,
                        'vit_customer_group': master_customer.vit_customer_group.id if master_customer.vit_customer_group else None,
                        'property_product_pricelist': master_customer.property_product_pricelist.id if master_customer.property_product_pricelist else None,
                        'status': 'success'
                    })

                except Exception as e:
                    errors.append({
                        'customer_code': data.get('customer_code'),
                        'message': f"Exception: {str(e)}"
                    })

            return {
                'code': 200 if not errors else 207,
                'status': 'success' if not errors else 'partial_success',
                'updated_customers': updated,
                'errors': errors
            }

        except Exception as e:
            _logger.error(f"Error updating master customer: {str(e)}")
            return {'code': 500, 'status': 'failed', 'message': str(e)}
    
class POSTMasterWarehouse(http.Controller):
    @http.route('/api/master_warehouse', type='json', auth='none', methods=['POST'], csrf=False)
    def post_master_warehouse(self, **kw):
        try:
            config = request.env['setting.config'].sudo().search([
                ('vit_config_server', '=', 'mc')
            ], limit=1)
 
            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}
 
            uid = request.session.authenticate(
                request.session.db,
                config.vit_config_username,
                config.vit_config_password_api
            )
            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}
 
            env = request.env
 
            data = request.get_json_data()
            items = data.get('items', [])
 
            if not isinstance(items, list):
                items = [items]
 
            if not items:
                return {'status': "Failed", 'code': 400, 'message': "No items provided"}
 
            created = []
            updated = []
            failed = []
 
            for item in items:
                code = item.get('code')
                name = item.get('name')
                company_name = item.get('company_name')
                transit_location_name = item.get('transit_location')
                is_transit = str(item.get('is_transit', '')).lower() in ['yes', 'y', 'true', '1']
 
                # ✅ Active/Archive boolean validation
                active = item.get('active', True)
                if not isinstance(active, bool):
                    if isinstance(active, str):
                        active = active.lower() not in ['false', '0', 'no']
                    else:
                        active = bool(active)
 
                if not code:
                    failed.append({'data': item, 'message': "Field 'code' is required"})
                    continue
                if not name:
                    failed.append({'data': item, 'message': "Field 'name' is required"})
                    continue
                try:
                    # company_id (prioritas) atau company_name
                    company, company_err = resolve_single_company(
                        env, item.get('company_id'), company_name)
                    if company_err:
                        failed.append({'data': item, 'message': company_err})
                        continue
                    company_name = company.name
 
                    # ✅ Cari juga warehouse yang sudah diarchive
                    existing = env['stock.warehouse'].sudo().with_context(
                        active_test=False
                    ).search([
                        ('code', '=', code),
                        ('company_id', '=', company.id)
                    ], limit=1)
 
                    if not existing:
                        existing = env['stock.warehouse'].sudo().with_context(
                            active_test=False
                        ).search([
                            ('name', '=', name),
                            ('company_id', '=', company.id)
                        ], limit=1)
 
                    transit_loc = None
                    if transit_location_name and transit_location_name.strip():
                        transit_location_name = transit_location_name.strip()
 
                        transit_loc = env['stock.location'].sudo().search([
                            ('complete_name', '=', transit_location_name),
                            ('company_id', '=', company.id)
                        ], limit=1)
 
                        if not transit_loc:
                            transit_loc = env['stock.location'].sudo().search([
                                ('complete_name', '=', transit_location_name)
                            ], limit=1)
 
                        if not transit_loc:
                            transit_loc = env['stock.location'].sudo().search([
                                ('name', '=', transit_location_name),
                                ('company_id', '=', company.id)
                            ], limit=1)
 
                        if not transit_loc:
                            failed.append({
                                'data': item,
                                'company_name': company_name,
                                'message': f"Transit location '{transit_location_name}' not found for company '{company_name}'"
                            })
                            continue
 
                    if existing:
                        was_archived = not existing.active
 
                        # Unarchive dulu jika archived
                        if not existing.active and active:
                            existing.sudo().with_context(
                                active_test=False,
                                tracking_disable=True,
                                mail_notrack=True
                            ).write({'active': True})
 
                        update_values = {
                            'name': name,
                            'code': code,
                            'active': active,  # ✅ TAMBAHAN
                        }
                        if transit_loc:
                            update_values['location_transit'] = transit_loc.id
 
                        existing.sudo().with_context(
                            allowed_company_ids=[company.id],
                            active_test=False,
                            no_recompute=True,
                            tracking_disable=True,
                            mail_notrack=True
                        ).write(update_values)
 
                        if is_transit and existing.location_transit:
                            existing.location_transit.sudo().write({'usage': 'transit'})
 
                        env.cr.commit()
 
                        # ✅ Tentukan action berdasarkan kondisi
                        if was_archived and active:
                            action = 'unarchived & updated'
                        elif not active:
                            action = 'archived'
                        else:
                            action = 'updated'
 
                        updated.append({
                            'id': existing.id,
                            'code': existing.code,
                            'name': existing.name,
                            'company_id': company.id,
                            'company_name': company.name,
                            'active': existing.active,  # ✅ TAMBAHAN
                            'was_archived': was_archived,
                            'transit_location': existing.location_transit.complete_name if existing.location_transit else None,
                            'transit_location_usage': existing.location_transit.usage if existing.location_transit else None,
                            'action': action
                        })
 
                    else:
                        create_values = {
                            'name': name,
                            'code': code,
                            'company_id': company.id,
                            'create_uid': uid,
                            'active': active,  # ✅ TAMBAHAN
                        }
                        if transit_loc:
                            create_values['location_transit'] = transit_loc.id
 
                        wh = env['stock.warehouse'].sudo().with_context(
                            allowed_company_ids=[company.id]
                        ).create(create_values)
 
                        if is_transit and wh.location_transit:
                            wh.location_transit.sudo().write({'usage': 'transit'})
 
                        env.cr.commit()
 
                        created.append({
                            'id': wh.id,
                            'code': wh.code,
                            'name': wh.name,
                            'company_id': company.id,
                            'company_name': company.name,
                            'active': wh.active,  # ✅ TAMBAHAN
                            'transit_location': wh.location_transit.complete_name if wh.location_transit else None,
                            'transit_location_usage': wh.location_transit.usage if wh.location_transit else None,
                            'action': 'created'
                        })
 
                except Exception as e:
                    env.cr.rollback()
                    error_msg = str(e)
 
                    if 'stock_warehouse_warehouse_name_uniq' in error_msg:
                        error_msg = f"Warehouse name '{name}' already exists in company '{company_name}'"
                    elif 'stock_warehouse_code_uniq' in error_msg or 'duplicate key' in error_msg.lower():
                        error_msg = f"Warehouse code '{code}' already exists in company '{company_name}'"
 
                    failed.append({
                        'data': item,
                        'company_name': company_name if company_name else 'Unknown',
                        'message': error_msg
                    })
 
            return {
                'code': 200 if not failed else 207,
                'status': 'success' if not failed else 'partial_success',
                'message': f"Processed {len(items)} items: {len(created)} created, {len(updated)} updated, {len(failed)} failed",
                'summary': {
                    'total': len(items),
                    'created': len(created),
                    'updated': len(updated),
                    'failed': len(failed)
                },
                'created': created,
                'updated': updated,
                'failed': failed,
            }
 
        except Exception as e:
            request.env.cr.rollback()
            return {
                'status': "Failed",
                'code': 500,
                'message': f"Server error: {str(e)}"
            }

class POSTMappingTax(http.Controller):

    @http.route('/api/mapping_tax', type='json', auth='none', methods=['POST'], csrf=False)
    def post_mapping_tax(self, **kw):
        try:
            # Auth
            config = request.env['setting.config'].sudo().search([
                ('vit_config_server', '=', 'mc')
            ], limit=1)

            if not config:
                return {'status': 'Failed', 'code': 500, 'message': 'Configuration not found.'}

            uid = request.session.authenticate(
                request.session.db,
                config.vit_config_username,
                config.vit_config_password_api
            )
            if not uid:
                return {'status': 'Failed', 'code': 401, 'message': 'Authentication failed.'}

            env = request.env
            data = request.get_json_data()
            items = data.get('items', [])

            if not isinstance(items, list):
                items = [items]
            if not items:
                return {'status': 'Failed', 'code': 400, 'message': 'No items provided.'}

            created = []
            updated = []
            failed = []

            for item in items:
                company_name    = item.get('company_name')
                warehouse_code  = item.get('warehouse_code')
                tax_code_name   = item.get('tax_code')
                tax_code_0_name = item.get('tax_code_0')

                # Validasi field wajib
                if not warehouse_code:
                    failed.append({'data': item, 'message': "Field 'warehouse_code' is required"})
                    continue

                try:
                    # Cari company: company_id (prioritas) atau company_name
                    company, company_err = resolve_single_company(
                        env, item.get('company_id'), company_name)
                    if company_err:
                        failed.append({'data': item, 'message': company_err})
                        continue
                    company_name = company.name

                    # Cari warehouse
                    warehouse = env['stock.warehouse'].sudo().search([
                        ('code', '=', warehouse_code),
                        ('company_id', '=', company.id)
                    ], limit=1)
                    if not warehouse:
                        failed.append({
                            'data': item,
                            'message': f"Warehouse code '{warehouse_code}' not found for company '{company_name}'."
                        })
                        continue

                    # Cari tax code (opsional)
                    tax_code = False
                    if tax_code_name:
                        tax_code = env['account.tax'].sudo().search([
                            ('name', '=', tax_code_name),
                            ('company_id', '=', company.id),
                            ('type_tax_use', '=', 'sale')
                        ], limit=1)
                        if not tax_code:
                            failed.append({
                                'data': item,
                                'message': f"Tax code '{tax_code_name}' not found for company '{company_name}'."
                            })
                            continue

                    # Cari tax code 0 (opsional)
                    tax_code_0 = False
                    if tax_code_0_name:
                        tax_code_0 = env['account.tax'].sudo().search([
                            ('name', '=', tax_code_0_name),
                            ('company_id', '=', company.id),
                            ('type_tax_use', '=', 'sale')
                        ], limit=1)
                        if not tax_code_0:
                            failed.append({
                                'data': item,
                                'message': f"Tax code 0 '{tax_code_0_name}' not found for company '{company_name}'."
                            })
                            continue

                    vals = {
                        'company_id':      company.id,
                        'gm_warehouse_id': warehouse.id,
                        'gm_tax_code':     tax_code.id if tax_code else False,
                        'gm_tax_code_0':   tax_code_0.id if tax_code_0 else False,
                    }

                    # Cek existing berdasarkan warehouse (unique)
                    existing = env['mapping.tax'].sudo().search([
                        ('gm_warehouse_id', '=', warehouse.id)
                    ], limit=1)

                    if existing:
                        existing.sudo().with_context(
                            allowed_company_ids=[company.id]
                        ).write(vals)
                        env.cr.commit()

                        updated.append({
                            'id':             existing.id,
                            'company_name':   company.name,
                            'warehouse_code': warehouse.code,
                            'warehouse_name': warehouse.name,
                            'tax_code':       existing.gm_tax_code.name if existing.gm_tax_code else None,
                            'tax_code_0':     existing.gm_tax_code_0.name if existing.gm_tax_code_0 else None,
                            'action':         'updated'
                        })

                    else:
                        rec = env['mapping.tax'].sudo().with_context(
                            allowed_company_ids=[company.id]
                        ).create(vals)
                        env.cr.commit()

                        created.append({
                            'id':             rec.id,
                            'company_name':   company.name,
                            'warehouse_code': warehouse.code,
                            'warehouse_name': warehouse.name,
                            'tax_code':       rec.gm_tax_code.name if rec.gm_tax_code else None,
                            'tax_code_0':     rec.gm_tax_code_0.name if rec.gm_tax_code_0 else None,
                            'action':         'created'
                        })

                except Exception as e:
                    env.cr.rollback()
                    failed.append({
                        'data': item,
                        'message': str(e)
                    })

            return {
                'code':    200 if not failed else 207,
                'status':  'success' if not failed else 'partial_success',
                'message': f"Processed {len(items)} items: {len(created)} created, {len(updated)} updated, {len(failed)} failed",
                'summary': {
                    'total':   len(items),
                    'created': len(created),
                    'updated': len(updated),
                    'failed':  len(failed)
                },
                'created': created,
                'updated': updated,
                'failed':  failed,
            }

        except Exception as e:
            request.env.cr.rollback()
            return {'status': 'Failed', 'code': 500, 'message': f"Server error: {str(e)}"}
        
class POSTItemCategory(http.Controller):

    # Helper function untuk create kategori ber-level
    def get_or_create_category(self, env, category_path):
        names = [x.strip() for x in category_path.split('/')]
        
        parent_id = False
        last_category = None
        full_path = []

        for name in names:
            category = env['product.category'].sudo().search([
                ('name', '=', name),
                ('parent_id', '=', parent_id or False)
            ], limit=1)

            if not category:   # jika belum ada → create
                category = env['product.category'].sudo().create({
                    'name': name,
                    'parent_id': parent_id or False
                })

            parent_id = category.id
            last_category = category
            full_path.append(name)

        return last_category, " / ".join(full_path)


    @http.route('/api/item_category', type='json', auth='none', methods=['POST'], csrf=False)
    def post_item_group(self, **kw):
        try:
            # Authentication
            config = request.env['setting.config'].sudo().search([
                ('vit_config_server', '=', 'mc')
            ], limit=1)

            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}

            uid = request.session.authenticate(
                request.session.db,
                config.vit_config_username,
                config.vit_config_password_api
            )

            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}

            env = request.env(user=request.env.ref('base.user_admin').id)

            data = request.get_json_data()
            items = data.get('items', [])
            if not isinstance(items, list):
                items = [data]

            created, updated, failed = [], [], []

            for data_item in items:
                try:
                    # CASE 1: input menggunakan category_path = "All / Elektronik / Komponen"
                    if data_item.get('category_path'):
                        category_obj, full_path = self.get_or_create_category(env, data_item['category_path'])

                        created.append({
                            'id': category_obj.id,
                            'name': category_obj.name,
                            'path': full_path,
                            'action': 'created_or_existing'
                        })
                        continue

                    # CASE 2: fallback manual (pakai category_name seperti kode awal)
                    category_name = data_item.get('category_name')
                    if not category_name:
                        failed.append({'data': data_item, 'message': "Missing category_name or category_path"})
                        continue

                    existing_category = env['product.category'].sudo().search([
                        ('name', '=', category_name)
                    ], limit=1)

                    category_data = {'name': category_name}
                    if data_item.get('parent_category_id'):
                        category_data['parent_id'] = data_item.get('parent_category_id')

                    if existing_category:
                        existing_category.write(category_data)
                        updated.append({
                            'id': existing_category.id,
                            'name': existing_category.name,
                            'action': 'updated'
                        })
                    else:
                        category = env['product.category'].sudo().create(category_data)
                        created.append({
                            'id': category.id,
                            'name': category.name,
                            'action': 'created'
                        })

                except Exception as e:
                    failed.append({'data': data_item, 'message': str(e)})

            return {
                'code': 200,
                'status': 'success',
                'created_or_existing': created,
                'updated': updated,
                'failed': failed
            }

        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process Categories: {str(e)}")
            return {'status': "Failed", 'code': 500, 'message': str(e)}
        
class POSTItemPoSCategory(http.Controller):
    @http.route('/api/pos_category', type='json', auth='none', methods=['POST'], csrf=False)
    def post_pos_category(self, **kw):
        try:
            # Authentication
            config = request.env['setting.config'].sudo().search([('vit_config_server', '=', 'mc')], limit=1)
            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}
            
            uid = request.session.authenticate(request.session.db, config.vit_config_username, config.vit_config_password_api)
            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}
            
            env = request.env(user=request.env.ref('base.user_admin').id)
            
            data = request.get_json_data()
            items = data.get('items', [])
            if not isinstance(items, list):
                items = [data]
            
            created = []  # To store successfully created POS categories
            updated = []  # To store successfully updated POS categories
            failed = []   # To store failed POS categories
            
            # Process each item
            for data_item in items:
                try:
                    category_name = data_item.get('category_name')
                    if not category_name:
                        failed.append({
                            'data': data_item,
                            'message': "Missing required field: category_name",
                            'id': None
                        })
                        continue
                    
                    # Check if POS category exists by name (pos.category tidak memiliki company_id)
                    existing_category = env['pos.category'].sudo().search([
                        ('name', '=', category_name),
                    ], limit=1)
                    
                    category_data = {
                        'name': category_name,
                    }
                    
                    # Add create_date if provided
                    if data_item.get('create_date'):
                        category_data['create_date'] = data_item.get('create_date')
                    
                    if existing_category:
                        # Update existing POS category
                        existing_category.write(category_data)
                        updated.append({
                            'id': existing_category.id,
                            'name': existing_category.name,
                            'action': 'updated'
                        })
                    else:
                        # Create new POS category
                        category_data['create_uid'] = uid
                        category = env['pos.category'].sudo().create(category_data)
                        created.append({
                            'id': category.id,
                            'name': category.name,
                            'action': 'created'
                        })
                        
                except Exception as e:
                    failed.append({
                        'data': data_item,
                        'message': f"Error: {str(e)}",
                        'id': None
                    })
            
            # Return response
            return {
                'code': 200,
                'status': 'success',
                'created_pos_categories': created,
                'updated_pos_categories': updated,
                'failed_pos_categories': failed
            }
            
        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process PoS Categories: {str(e)}")
            return {
                'status': "Failed",
                'code': 500,
                'message': f"Failed to process PoS Categories: {str(e)}"
            }

def _authenticate(env):
    config = env['setting.config'].sudo().search([('vit_config_server', '=', 'mc')], limit=1)
    if not config:
        return None, {'status': "Failed", 'code': 500, 'message': "Configuration not found."}
    
    uid = request.session.authenticate(
        request.session.db, 
        config.vit_config_username, 
        config.vit_config_password_api
    )
    if not uid:
        return None, {'status': "Failed", 'code': 401, 'message': "Authentication failed."}
    
    # ✅ Update environment dengan authenticated user
    request.env = api.Environment(request.env.cr, uid, request.env.context)
    
    return uid, None


# ── Shared helpers ───────────────────────────────────────────────────────
 
def _validate_company(env, company_name=None, company_id=None):
    """Validate and return company (company_id diprioritaskan, fallback company_name)."""
    company, err = resolve_single_company(env, company_id, company_name)
    if err:
        return None, {'status': "Failed", 'code': 400, 'message': err}
    return company, None
 
 
def _validate_locations(env, location_id, location_dest_id, company_id, company_name):
    """Bulk-validate source and destination locations."""
    locations = env['stock.location'].sudo().browse([location_id, location_dest_id])
    loc_map = {loc.id: loc for loc in locations}
 
    source = loc_map.get(location_id)
    dest = loc_map.get(location_dest_id)
 
    if not source or not source.exists():
        return None, None, {'status': "Failed", 'code': 400, 'message': f"Source location ID {location_id} not found."}
    if not dest or not dest.exists():
        return None, None, {'status': "Failed", 'code': 400, 'message': f"Destination location ID {location_dest_id} not found."}
    if source.company_id and source.company_id.id != company_id:
        return None, None, {
            'status': "Failed", 'code': 400,
            'message': f"Source location belongs to '{source.company_id.name}', not '{company_name}'."
        }
    if dest.company_id and dest.company_id.id != company_id:
        return None, None, {
            'status': "Failed", 'code': 400,
            'message': f"Destination location belongs to '{dest.company_id.name}', not '{company_name}'."
        }
    return source, dest, None
 
 
def _bulk_validate_products(env, move_lines, company_id, company_name):
    """
    Bulk-fetch all products in ONE query.
    Returns (product_map, errors_list).
    product_map = {product_code: product_record}
 
    >>> FIX: gunakan active_test=False supaya produk yang
    variant-nya sempat inactive (mismatch dengan template)
    tetap ketemu, dan pesan error membedakan
    "tidak ditemukan" vs "ditemukan tapi inactive" -
    jauh lebih mudah didiagnosis daripada error generik.
    """
    product_codes = list({line.get('product_code') for line in move_lines if line.get('product_code')})
 
    products = env['product.product'].sudo().with_context(active_test=False).search([
        ('default_code', 'in', product_codes),
        '|',
        ('company_id', '=', company_id),
        ('company_id', '=', False)
    ])
 
    product_map = {}
    inactive_codes = []
    for p in products:
        if not p.active:
            inactive_codes.append(p.default_code)
            continue
        if p.default_code not in product_map or p.company_id.id == company_id:
            product_map[p.default_code] = p
 
    missing = [
        code for code in product_codes
        if code not in product_map and code not in inactive_codes
    ]
 
    errors = []
    if missing:
        errors.append({
            'status': "Failed", 'code': 400,
            'message': f"Products not found or not accessible for company '{company_name}': {', '.join(missing)}"
        })
    if inactive_codes:
        errors.append({
            'status': "Failed", 'code': 400,
            'message': f"Products found but inactive/archived for company '{company_name}': {', '.join(inactive_codes)}"
        })
    if errors:
        return None, errors
    return product_map, []
 
 
def _validate_move_line_quantities(move_lines):
    """Validate quantities in move lines, return errors list."""
    errors = []
    for idx, line in enumerate(move_lines):
        qty = line.get('product_uom_qty')
        code = line.get('product_code', f'Line {idx + 1}')
        if qty is None:
            errors.append(f"{code}: missing quantity")
            continue
        try:
            if float(qty) <= 0:
                errors.append(f"{code}: quantity must be positive")
        except (ValueError, TypeError):
            errors.append(f"{code}: invalid quantity format")
    return errors
 
 
_MOVE_CONTEXT = {
    'tracking_disable': True,
    'mail_notrack': True,
    'mail_notify_force_send': False,
    'no_recompute': True,
}
 
 
def _build_move_vals_list(move_lines, product_map, picking_id, source_loc, dest_loc, company_id):
    move_vals_list = []
    for line in move_lines:
        product = product_map[line['product_code']]
        qty = float(line['product_uom_qty'])
        move_vals_list.append({
            'name': product.name,
            'product_id': product.id,
            'product_uom': product.uom_id.id,
            'product_uom_qty': qty,
            'quantity': qty,
            'picking_id': picking_id,
            'location_id': source_loc.id,
            'location_dest_id': dest_loc.id,
            'company_id': company_id,
            'state': 'draft',
        })
    return move_vals_list
 
 
# ── Goods Receipt ────────────────────────────────────────────────────────
 
class POSTGoodsReceipt(http.Controller):
 
    @http.route('/api/goods_receipt', type='json', auth='none', methods=['POST'], csrf=False)
    def post_goods_receipt(self, **kw):
        try:
            # ── Auth ──────────────────────────────────────────────────
            check_authorization()
            env = get_authenticated_env()
 
            data = request.get_json_data()
 
            # ── Required field checks ────────────────────────────────
            company_name = data.get('company_name')
            if not company_name and not data.get('company_id'):
                return {'status': "Failed", 'code': 400, 'message': "Field 'company_id' or 'company_name' is required."}
 
            picking_type_name = data.get('picking_type')
            location_id       = data.get('location_id')
            location_dest_id  = data.get('location_dest_id')
            scheduled_date    = data.get('scheduled_date')
            date_done         = data.get('date_done')
            transaction_id    = data.get('transaction_id')
            move_type         = data.get('move_type')
            move_lines        = data.get('move_lines', [])
 
            # ── Company ───────────────────────────────────────────────
            company, err = _validate_company(env, company_name, data.get('company_id'))
            if err:
                return err
            company_id = company.id
 
            # ── Duplicate check ──────────────────────────────────────
            existing = env['stock.picking'].sudo().search([
                ('vit_trxid', '=', transaction_id),
                ('picking_type_id.name', '=', 'Goods Receipts'),
                ('company_id', '=', company_id)
            ], limit=1)
            if existing:
                return {
                    'code': 400, 'status': 'failed',
                    'message': 'Goods Receipt already exists',
                    'id': existing.id, 'doc_num': existing.name,
                    'company_name': existing.company_id.name
                }
 
            # ── Picking type ─────────────────────────────────────────
            picking_type = env['stock.picking.type'].sudo().search([
                ('name', '=', picking_type_name),
                ('default_location_dest_id', '=', location_dest_id),
                ('company_id', '=', company_id)
            ], limit=1)
            if not picking_type:
                return {'status': "Failed", 'code': 400,
                        'message': f"Picking type '{picking_type_name}' not found for company '{company.name}'."}
 
            # ── Locations ─────────────────────────────────────────────
            source_loc, dest_loc, err = _validate_locations(
                env, location_id, location_dest_id, company_id, company.name)
            if err:
                return err
 
            # ── Products & Quantities ────────────────────────────────
            if not move_lines:
                return {'status': "Failed", 'code': 400, 'message': "move_lines cannot be empty."}
 
            qty_errors = _validate_move_line_quantities(move_lines)
            product_map, prod_errors = _bulk_validate_products(env, move_lines, company_id, company.name)
 
            all_errors = (prod_errors or []) + (["Invalid quantities: " + ", ".join(qty_errors)] if qty_errors else [])
            if all_errors:
                return {'status': "Failed", 'code': 400, 'message': "; ".join(
                    e['message'] if isinstance(e, dict) else e for e in all_errors)}
 
            # ── Create picking ───────────────────────────────────────
            goods_receipt = env['stock.picking'].sudo().with_context(**_MOVE_CONTEXT).create({
                'picking_type_id': picking_type.id,
                'location_id': source_loc.id,
                'location_dest_id': dest_loc.id,
                'move_type': move_type,
                'scheduled_date': scheduled_date,
                'date_done': date_done,
                'vit_trxid': transaction_id,
                'company_id': company_id,
            })
 
            # ── Bulk create move lines ───────────────────────────────
            move_vals_list = _build_move_vals_list(
                move_lines, product_map, goods_receipt.id, source_loc, dest_loc, company_id)
            env['stock.move'].sudo().with_context(**_MOVE_CONTEXT).create(move_vals_list)
 
            # ── Unlink followers & Validate ──────────────────────────
            goods_receipt.sudo().message_follower_ids.unlink()
            goods_receipt.sudo().with_context(
                **_MOVE_CONTEXT,
                skip_backorder=True,
                immediate_transfer=True,
                skip_subscribe=True,
            ).button_validate()
 
            return {
                'code': 200, 'status': 'success',
                'message': 'Goods Receipt created and validated successfully',
                'id': goods_receipt.id,
                'doc_num': goods_receipt.name,
                'company_name': goods_receipt.company_id.name
            }
 
        except werkzeug.exceptions.Unauthorized as e:
            return {'status': "Failed", 'code': 401, 'message': str(e)}
 
        except Exception as e:
            request.env.cr.rollback()
            _logger.error("Failed to create Goods Receipt: %s", e, exc_info=True)
            return {'status': "Failed", 'code': 500, 'message': f"Failed to create Goods Receipt: {e}"}
 
 
# ── Goods Issue ──────────────────────────────────────────────────────────
 
class POSTGoodsIssue(http.Controller):
 
    @http.route('/api/goods_issue', type='json', auth='none', methods=['POST'], csrf=False)
    def post_goods_issue(self, **kw):
        try:
            # ── Auth ──────────────────────────────────────────────────
            check_authorization()
            env = get_authenticated_env()
 
            data = request.get_json_data()
 
            # ── Required fields ──────────────────────────────────────
            required_fields = ['picking_type', 'location_id', 'location_dest_id',
                                'scheduled_date', 'transaction_id', 'move_type', 'move_lines']
            missing_fields = [f for f in required_fields if not data.get(f)]
            if not data.get('company_id') and not data.get('company_name'):
                missing_fields.insert(0, 'company_id/company_name')
            if missing_fields:
                return {'status': "Failed", 'code': 400,
                        'message': f"Missing required fields: {', '.join(missing_fields)}"}
 
            company_name      = data.get('company_name')
            picking_type_name = data['picking_type']
            location_id       = data['location_id']
            location_dest_id  = data['location_dest_id']
            scheduled_date    = data['scheduled_date']
            date_done         = data.get('date_done')
            transaction_id    = data['transaction_id']
            move_type         = data['move_type']
            move_lines        = data['move_lines']
 
            # ── Company ───────────────────────────────────────────────
            company, err = _validate_company(env, company_name, data.get('company_id'))
            if err:
                return err
            company_id = company.id
 
            # ── Duplicate check ──────────────────────────────────────
            existing = env['stock.picking'].sudo().search([
                ('vit_trxid', '=', transaction_id),
                ('picking_type_id.name', '=', 'Goods Issue'),
                ('company_id', '=', company_id)
            ], limit=1)
            if existing:
                return {
                    'code': 409, 'status': 'failed',
                    'message': 'Goods Issue already exists',
                    'data': {'id': existing.id, 'doc_num': existing.name,
                             'company_name': existing.company_id.name}
                }
 
            # ── Picking type ─────────────────────────────────────────
            picking_type = env['stock.picking.type'].sudo().search([
                ('name', '=', picking_type_name),
                ('default_location_src_id', '=', location_id),
                ('company_id', '=', company_id)
            ], limit=1)
            if not picking_type:
                return {'status': "Failed", 'code': 400,
                        'message': f"Picking type '{picking_type_name}' not found for company '{company.name}'."}
 
            # ── Locations ─────────────────────────────────────────────
            source_loc, dest_loc, err = _validate_locations(
                env, location_id, location_dest_id, company_id, company.name)
            if err:
                return err
 
            # ── Quantity & Products ──────────────────────────────────
            qty_errors = _validate_move_line_quantities(move_lines)
            product_map, prod_errors = _bulk_validate_products(env, move_lines, company_id, company.name)
 
            all_errors = (prod_errors or []) + (["Invalid quantities: " + ", ".join(qty_errors)] if qty_errors else [])
            if all_errors:
                return {'status': "Failed", 'code': 400, 'message': "; ".join(
                    e['message'] if isinstance(e, dict) else e for e in all_errors)}
 
            # ── Create picking ───────────────────────────────────────
            gi_vals = {
                'picking_type_id': picking_type.id,
                'location_id': source_loc.id,
                'location_dest_id': dest_loc.id,
                'move_type': move_type,
                'scheduled_date': scheduled_date,
                'vit_trxid': transaction_id,
                'company_id': company_id,
            }
            if date_done:
                gi_vals['date_done'] = date_done
 
            goods_issue = env['stock.picking'].sudo().with_context(**_MOVE_CONTEXT).create(gi_vals)
 
            # ── Bulk create move lines ───────────────────────────────
            move_vals_list = _build_move_vals_list(
                move_lines, product_map, goods_issue.id, source_loc, dest_loc, company_id)
            env['stock.move'].sudo().with_context(**_MOVE_CONTEXT).create(move_vals_list)
 
            # ── Unlink followers & Validate ──────────────────────────
            goods_issue.sudo().message_follower_ids.unlink()
            goods_issue.sudo().with_context(
                **_MOVE_CONTEXT,
                skip_backorder=True,
                immediate_transfer=True,
                skip_subscribe=True,
            ).button_validate()
 
            return {
                'code': 200, 'status': 'success',
                'message': 'Goods Issue created and validated successfully',
                'data': {
                    'id': goods_issue.id,
                    'doc_num': goods_issue.name,
                    'company_name': goods_issue.company_id.name
                }
            }
 
        except werkzeug.exceptions.Unauthorized as e:
            return {'status': "Failed", 'code': 401, 'message': str(e)}
 
        except Exception as e:
            request.env.cr.rollback()
            _logger.error("Failed to create Goods Issue: %s", e, exc_info=True)
            return {'status': "Failed", 'code': 500, 'message': f"Failed to create Goods Issue: {e}"}
        

class POSTPurchaseOrderFromSAP(http.Controller):
    @http.route('/api/purchase_order', type='json', auth='none', methods=['POST'], csrf=False)
    def post_purchase_order(self, **kw):
        try:
            # Authentication
            config = request.env['setting.config'].sudo().search([('vit_config_server', '=', 'mc')], limit=1)
            if not config:
                return {'status': "Failed", 'code': 500, 'message': "Configuration not found."}

            uid = request.session.authenticate(
                request.session.db,
                config.vit_config_username,
                config.vit_config_password_api
            )
            if not uid:
                return {'status': "Failed", 'code': 401, 'message': "Authentication failed."}

            env = request.env
            data = request.get_json_data()
            
            # ✅ Cek apakah ini request untuk close PO
            transaction_id = data.get('transaction_id')
            close_po = data.get('close_po')
            
            # ✅ SCENARIO 1: Update PO (Close PO) - hanya butuh transaction_id dan close_po
            if close_po is not None:
                # Validasi required fields untuk close
                if not transaction_id:
                    return {
                        'status': "Failed",
                        'code': 400,
                        'message': "Missing required field: transaction_id"
                    }
                
                # Validasi close_po harus boolean
                if not isinstance(close_po, bool):
                    return {
                        'status': "Failed",
                        'code': 400,
                        'message': "Invalid data: close_po must be a boolean"
                    }
                
                # Cari PO berdasarkan transaction_id (+ company_id / company_name jika dikirim)
                po_domain = [('vit_trxid', '=', transaction_id)]
                if data.get('company_id') or data.get('company_name'):
                    po_company, po_company_err = resolve_single_company(
                        env, data.get('company_id'), data.get('company_name'))
                    if po_company_err:
                        return {'status': "Failed", 'code': 400, 'message': po_company_err}
                    po_domain.append(('company_id', '=', po_company.id))
                purchase_order = env['purchase.order'].sudo().search(po_domain, limit=1)
                
                if not purchase_order:
                    return {
                        'code': 404,
                        'status': 'error',
                        'message': 'Purchase Order not found',
                        'transaction_id': transaction_id
                    }
                
                # Jika close_po = true, jalankan button_done
                # Jika close_po = true, jalankan button_done
                if close_po:
                    try:
                        purchase_order.button_done()
                        purchase_order.write({'write_uid': uid})
                        
                        # ✅ TAMBAHAN: Auto cancel receipt yang ready
                        picking_ids = env['stock.picking'].sudo().search([
                            ('purchase_id', '=', purchase_order.id),
                            ('state', 'in', ['assigned', 'confirmed', 'waiting'])  # Status yang belum done
                        ])
                        
                        cancelled_receipts = []
                        if picking_ids:
                            for picking in picking_ids:
                                try:
                                    picking.action_cancel()  # Cancel receipt
                                    cancelled_receipts.append(picking.name)
                                    _logger.info(f"Receipt {picking.name} cancelled successfully")
                                except Exception as pick_error:
                                    _logger.warning(f"Failed to cancel receipt {picking.name}: {str(pick_error)}")
                        
                        return {
                            'code': 200,
                            'status': 'success',
                            'message': 'Purchase Order closed successfully',
                            'data': {
                                'id': purchase_order.id,
                                'doc_num': purchase_order.name,
                                'company_name': purchase_order.company_id.name,
                                'transaction_id': transaction_id,
                                'state': purchase_order.state,
                                'close_po': close_po,
                                'receipts_cancelled': cancelled_receipts
                            }
                        }
                    except Exception as e:
                        _logger.error(f"Failed to close PO {purchase_order.name}: {str(e)}")
                        return {
                            'code': 500,
                            'status': 'error',
                            'message': f'Failed to close Purchase Order: {str(e)}',
                            'transaction_id': transaction_id
                        }
                else:
                    # close_po = false, hanya update write_uid
                    purchase_order.write({'write_uid': uid})
                    
                    return {
                        'code': 200,
                        'status': 'success',
                        'message': 'Purchase Order updated successfully',
                        'data': {
                            'id': purchase_order.id,
                            'doc_num': purchase_order.name,
                            'company_name': purchase_order.company_id.name,
                            'transaction_id': transaction_id,
                            'state': purchase_order.state,
                            'close_po': close_po
                        }
                    }
            
            # ✅ SCENARIO 2: Create PO baru - butuh semua field lengkap
            # Validasi input fields yang required untuk create
            required_fields = ['customer_code', 'currency_id', 
                             'date_order', 'transaction_id', 'expected_arrival', 'picking_type', 
                             'location_id', 'order_line']
            missing_fields = [f for f in required_fields if not data.get(f)]
            if not data.get('company_id') and not data.get('company_name'):
                missing_fields.insert(0, 'company_id/company_name')
            
            if missing_fields:
                return {
                    'status': "Failed",
                    'code': 400,
                    'message': f"Missing required fields: {', '.join(missing_fields)}"
                }

            company_name = data.get('company_name')
            customer_code = data['customer_code']
            vendor_reference = data.get('vendor_reference')
            currency_name = data['currency_id']
            date_order = data['date_order']
            expected_arrival = data['expected_arrival']
            picking_type_name = data['picking_type']
            location_id = data['location_id']
            order_line = data['order_line']

            # Validate company: company_id (prioritas) atau company_name
            company, company_err = resolve_single_company(env, data.get('company_id'), company_name)
            if company_err:
                return {
                    'status': "Failed",
                    'code': 400,
                    'message': company_err
                }
            company_name = company.name
            company_id = company.id

            # Check duplicate PO
            existing_po = env['purchase.order'].sudo().search([
                ('vit_trxid', '=', transaction_id),
                ('company_id', '=', company_id)
            ], limit=1)

            if existing_po:
                return {
                    'code': 409,
                    'status': 'failed',
                    'message': 'Purchase Order already exists',
                    'data': {
                        'id': existing_po.id,
                        'doc_num': existing_po.name,
                        'company_name': existing_po.company_id.name,
                        'state': existing_po.state
                    }
                }

            # ✅ Validate customer (vendor) - terima partner milik company ATAU shared
            customer = env['res.partner'].sudo().search([
                ('customer_code', '=', customer_code),
                '|',
                ('company_id', '=', company_id),
                ('company_id', '=', False)
            ], limit=1)
            
            if not customer:
                return {
                    'status': "Failed",
                    'code': 400,
                    'message': f"Customer with code '{customer_code}' not found or not accessible for company '{company.name}'."
                }
            
            customer_id = customer.id

            # Validate currency
            currency = env['res.currency'].sudo().search([('name', '=', currency_name)], limit=1)
            if not currency:
                return {
                    'status': "Failed",
                    'code': 400,
                    'message': f"Currency '{currency_name}' not found."
                }
            currency_id = currency.id

            # ✅ Validate picking type dengan company eksplisit
            picking_types = env['stock.picking.type'].sudo().search([
                ('name', '=', picking_type_name),
                ('default_location_dest_id', '=', location_id),
                ('company_id', '=', company_id)
            ], limit=1)

            if not picking_types:
                return {
                    'status': "Failed",
                    'code': 400,
                    'message': f"Picking type '{picking_type_name}' with location_id '{location_id}' not found for company '{company.name}'."
                }

            # ✅ Validate order_line not empty
            if not order_line:
                return {
                    'status': "Failed",
                    'code': 400,
                    'message': "Order lines cannot be empty."
                }

            # ✅ PERBAIKAN: Validate all products - terima produk milik company ATAU shared
            missing_products = []
            invalid_quantities = []
            missing_taxes = []
            
            for idx, line in enumerate(order_line):
                product_code = line.get('product_code')
                product_uom_qty = line.get('product_uom_qty')
                price_unit = line.get('price_unit')
                taxes_name = line.get('taxes_ids')
                
                # Validate required fields in order line
                if not product_code:
                    missing_products.append(f"Line {idx + 1}: missing product_code")
                    continue
                
                if product_uom_qty is None:
                    invalid_quantities.append(f"{product_code}: missing quantity")
                    continue
                
                if price_unit is None:
                    invalid_quantities.append(f"{product_code}: missing price_unit")
                    continue
                
                try:
                    qty = float(product_uom_qty)
                    if qty <= 0:
                        invalid_quantities.append(f"{product_code}: quantity must be positive")
                    
                    price = float(price_unit)
                    if price < 0:
                        invalid_quantities.append(f"{product_code}: price_unit cannot be negative")
                except (ValueError, TypeError):
                    invalid_quantities.append(f"{product_code}: invalid number format")
                    continue
                
                # ✅ PERBAIKAN: Validate product - terima milik company atau shared
                product_id = env['product.product'].sudo().search([
                    ('default_code', '=', product_code),
                    '|',
                    ('company_id', '=', company_id),
                    ('company_id', '=', False)
                ], limit=1)
                
                if not product_id:
                    missing_products.append(product_code)
                
                # Validate tax jika ada
                if taxes_name:
                    tax = env['account.tax'].sudo().search([
                        ('name', '=', taxes_name),
                        ('company_id', '=', company_id)
                    ], limit=1)
                    if not tax:
                        missing_taxes.append(f"{taxes_name} (for product {product_code})")

            # ✅ Consolidated error messages
            errors = []
            if missing_products:
                errors.append(f"Products not found or not accessible for company '{company.name}': {', '.join(missing_products)}")
            if invalid_quantities:
                errors.append(f"Invalid values: {', '.join(invalid_quantities)}")
            if missing_taxes:
                errors.append(f"Taxes not found: {', '.join(missing_taxes)}")
            
            if errors:
                return {
                    'status': "Failed",
                    'code': 400,
                    'message': "; ".join(errors)
                }

            # ✅ PERBAIKAN: Build purchase order lines dengan filter yang sama
            purchase_order_lines = []
            for line in order_line:
                product_code = line.get('product_code')
                product_uom_qty = float(line.get('product_uom_qty'))
                price_unit = float(line.get('price_unit'))
                taxes_name = line.get('taxes_ids')
                vit_line_number_sap = line.get('line_number_sap')

                # ✅ Cari produk yang milik company ini atau shared
                product_id = env['product.product'].sudo().search([
                    ('default_code', '=', product_code),
                    '|',
                    ('company_id', '=', company_id),
                    ('company_id', '=', False)
                ], limit=1)

                po_line = {
                    'name': product_id.name,
                    'product_id': product_id.id,
                    'product_qty': product_uom_qty,
                    'price_unit': price_unit,
                    'vit_line_number_sap': vit_line_number_sap,
                    'product_uom': product_id.uom_id.id,
                }
                
                # Add tax if provided
                if taxes_name:
                    tax = env['account.tax'].sudo().search([
                        ('name', '=', taxes_name),
                        ('company_id', '=', company_id)
                    ], limit=1)
                    po_line['taxes_id'] = [(6, 0, [tax.id])]
                
                purchase_order_lines.append((0, 0, po_line))

            # Create purchase order
            purchase_order = env['purchase.order'].sudo().create({
                'partner_id': customer_id,
                'partner_ref': vendor_reference,
                'currency_id': currency_id,
                'date_order': date_order,
                'date_planned': expected_arrival,
                'vit_trxid': transaction_id,
                'picking_type_id': picking_types.id,
                'company_id': company_id,
                'create_uid': uid,
                'user_id': uid,
                'order_line': purchase_order_lines,
            })

            # Confirm purchase order
            purchase_order.button_confirm()

            # ✅ Update related pickings dengan company yang benar
            picking_ids = env['stock.picking'].sudo().search([('purchase_id', '=', purchase_order.id)])
            if picking_ids:
                for picking in picking_ids:
                    for move in picking.move_ids_without_package:
                        move.product_uom_qty = move.quantity
                    picking.write({
                        'origin': purchase_order.name,
                        'vit_trxid': transaction_id,
                        'company_id': company_id
                    })

            return {
                'code': 200,
                'status': 'success',
                'message': 'Purchase Order created and validated successfully',
                'data': {
                    'id': purchase_order.id,
                    'doc_num': purchase_order.name,
                    'company_name': purchase_order.company_id.name,
                    'transaction_id': transaction_id,
                    'state': purchase_order.state
                }
            }

        except Exception as e:
            request.env.cr.rollback()
            _logger.error(f"Failed to process Purchase Order: {str(e)}", exc_info=True)
            return {
                'status': "Failed",
                'code': 500,
                'message': f"Failed to process Purchase Order: {str(e)}"
            }