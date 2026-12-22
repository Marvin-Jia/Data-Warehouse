"""schema_v2.sql 全表列序（机械提取自 DDL，勿手改）。"""

COLS = {
    'sales.t_member':
        ['id', 'member_no', 'nickname', 'real_name', 'phone', 'email', 'gender', 'birthday', 'member_level', 'register_channel', 'province', 'city', 'district', 'register_time', 'last_login_time', 'status', 'is_deleted', 'created_at', 'updated_at'],
    'sales.t_category':
        ['id', 'category_code', 'category_name', 'parent_id', 'category_level', 'is_leaf', 'sort_order', 'status', 'created_at', 'updated_at'],
    'sales.t_product':
        ['id', 'product_no', 'product_name', 'category_id', 'brand_name', 'unit', 'weight_g', 'status', 'is_deleted', 'created_at', 'updated_at'],
    'sales.t_product_sku':
        ['id', 'product_id', 'sku_code', 'sku_name', 'spec_json', 'barcode', 'sale_price', 'cost_price', 'weight_g', 'status', 'is_deleted', 'created_at', 'updated_at'],
    'sales.t_order':
        ['id', 'order_no', 'member_id', 'order_channel', 'order_status', 'order_time', 'pay_time', 'ship_time', 'finish_time', 'cancel_time', 'total_amount', 'discount_amount', 'freight_amount', 'pay_amount', 'receiver_name', 'receiver_phone', 'receiver_province', 'receiver_city', 'receiver_district', 'receiver_address', 'warehouse_id', 'salesperson_id', 'remark', 'is_deleted', 'created_at', 'updated_at'],
    'sales.t_order_item':
        ['id', 'order_id', 'order_no', 'sku_id', 'product_name', 'sku_spec', 'quantity', 'sale_price', 'discount_amount', 'item_amount', 'refund_status', 'refund_amount', 'created_at', 'updated_at'],
    'sales.t_payment':
        ['id', 'pay_no', 'order_id', 'order_no', 'member_id', 'pay_channel', 'pay_amount', 'pay_status', 'trade_no', 'pay_time', 'created_at', 'updated_at'],
    'sales.t_refund':
        ['id', 'refund_no', 'order_id', 'order_no', 'order_item_id', 'member_id', 'refund_type', 'refund_amount', 'reason', 'status', 'apply_time', 'audit_time', 'refund_time', 'created_at', 'updated_at'],
    'sales.t_datagen_log':
        ['id', 'run_date', 'mode', 'status', 'rows_written', 'started_at', 'finished_at', 'message', 'created_at', 'updated_at'],
    'logistics.t_warehouse':
        ['id', 'warehouse_code', 'warehouse_name', 'warehouse_type', 'province', 'city', 'address', 'contact_name', 'contact_phone', 'status', 'created_at', 'updated_at'],
    'logistics.t_inventory':
        ['id', 'warehouse_id', 'sku_id', 'qty_on_hand', 'qty_locked', 'qty_available', 'safety_stock', 'version', 'created_at', 'updated_at'],
    'logistics.t_inventory_txn':
        ['id', 'warehouse_id', 'sku_id', 'txn_type', 'direction', 'quantity', 'before_qty', 'after_qty', 'ref_order_no', 'operator_id', 'txn_time', 'created_at', 'updated_at'],
    'logistics.t_shipment':
        ['id', 'shipment_no', 'order_id', 'order_no', 'warehouse_id', 'carrier_code', 'tracking_no', 'ship_status', 'freight_amount', 'receiver_name', 'receiver_phone', 'receiver_address', 'ship_time', 'sign_time', 'created_at', 'updated_at'],
    'logistics.t_tracking':
        ['id', 'shipment_id', 'tracking_no', 'node_time', 'node_status', 'node_desc', 'node_location', 'created_at', 'updated_at'],
    'hr.t_department':
        ['id', 'dept_code', 'dept_name', 'parent_id', 'dept_path', 'leader_emp_id', 'sort_order', 'status', 'created_at', 'updated_at'],
    'hr.t_position':
        ['id', 'position_code', 'position_name', 'dept_id', 'position_family', 'position_level', 'status', 'created_at', 'updated_at'],
    'hr.t_employee':
        ['id', 'emp_no', 'emp_name', 'gender', 'birthday', 'id_card_no', 'phone', 'email', 'dept_id', 'position_id', 'direct_manager_id', 'hire_date', 'regular_date', 'leave_date', 'emp_status', 'work_city', 'education', 'recruit_channel', 'is_deleted', 'created_at', 'updated_at'],
    'hr.t_attendance':
        ['id', 'emp_id', 'attend_date', 'check_in_time', 'check_out_time', 'attend_status', 'late_minutes', 'work_hours', 'overtime_hours', 'created_at', 'updated_at'],
    'hr.t_payroll':
        ['id', 'pay_month', 'emp_id', 'emp_no', 'dept_id', 'base_salary', 'position_salary', 'performance_salary', 'bonus', 'overtime_pay', 'allowance', 'gross_pay', 'social_insurance', 'housing_fund', 'income_tax', 'deduction', 'net_pay', 'pay_status', 'pay_date', 'created_at', 'updated_at'],
    'finance.t_subject':
        ['id', 'subject_code', 'subject_name', 'parent_code', 'subject_type', 'balance_direction', 'subject_level', 'is_leaf', 'status', 'created_at', 'updated_at'],
    'finance.t_account':
        ['id', 'account_code', 'account_name', 'account_type', 'bank_name', 'account_no', 'currency', 'balance', 'status', 'created_at', 'updated_at'],
    'finance.t_voucher':
        ['id', 'voucher_no', 'voucher_date', 'fiscal_period', 'biz_type', 'summary', 'total_debit', 'total_credit', 'source_no', 'attachment_count', 'maker_id', 'auditor_id', 'voucher_status', 'created_at', 'updated_at'],
    'finance.t_voucher_entry':
        ['id', 'voucher_id', 'entry_seq', 'subject_code', 'subject_name', 'summary', 'direction', 'amount', 'dept_id', 'created_at', 'updated_at'],
    'finance.t_settlement':
        ['id', 'settle_no', 'settle_channel', 'settle_period', 'start_date', 'end_date', 'order_count', 'gross_amount', 'fee_amount', 'refund_amount', 'net_amount', 'account_id', 'settle_status', 'settle_date', 'created_at', 'updated_at'],
    'finance.t_invoice':
        ['id', 'invoice_no', 'invoice_code', 'order_id', 'order_no', 'member_id', 'invoice_type', 'title_type', 'title_name', 'tax_no', 'amount', 'tax_rate', 'tax_amount', 'total_amount', 'status', 'issue_time', 'created_at', 'updated_at'],
    'finance.t_expense_claim':
        ['id', 'claim_no', 'emp_id', 'dept_id', 'expense_type', 'amount', 'reason', 'invoice_count', 'status', 'apply_date', 'auditor_id', 'audit_date', 'pay_date', 'created_at', 'updated_at'],
}
