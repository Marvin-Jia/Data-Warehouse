-- ============================================================================
-- 电商业务系统后端数据库 · 初版表结构 v1.0
-- ============================================================================
-- 目标引擎 : MySQL 8.0 (InnoDB, utf8mb4)
-- 库名     : ecommerce_db
-- 覆盖域   : 销售域(8) / 物流库存域(5) / 人事域(5) / 财务域(7)，共 25 张表
--
-- 设计约定（造数与数仓同步都依赖这些约定，勿随意打破）：
--   1. 不建物理外键，关系靠应用层维护；关联列一律建普通索引。
--   2. 每表统一三件套：id (BIGINT UNSIGNED 自增代理主键)、
--      created_at、updated_at (ON UPDATE 自动刷新，作数仓增量抽取水位)。
--   3. 金额一律 DECIMAL(12,2)（凭证/账户余额放宽到 14,2），禁止 FLOAT/DOUBLE。
--   4. 状态/枚举一律 TINYINT，枚举含义写全在列 COMMENT 里，造数按注释取值。
--   5. 业务单号 VARCHAR(32) 唯一键，规则：前缀+yyyyMMdd+6位序列，
--      如 SO20261222000001(订单)/RF(退款)/SH(发货)/PA(支付)/EX(报销)。
--   6. 下单/发货时对商品名、规格、单价做快照冗余，保证历史可回溯（数仓友好）。
--   7. 逻辑删除仅主数据用 is_deleted；交易流水表不做删除，用状态字段表达作废。
--
-- 数仓分层映射建议（同步时用）：
--   ODS : 25 张表 1:1 镜像（binlog CDC 或按 updated_at 增量拉取）
--   DIM : member / product / product_sku / product_category / warehouse /
--         department / position / employee / chart_of_accounts
--   DWD : dwd_trade_order_detail   = sales_order + sales_order_item + sku + member
--         dwd_trade_pay            = payment_record
--         dwd_trade_refund         = refund_order
--         dwd_stock_txn            = inventory_transaction
--         dwd_logistics_shipment   = shipment + logistics_tracking
--         dwd_hr_payroll           = payroll + employee + department
--         dwd_fin_voucher          = finance_voucher + finance_voucher_entry
-- ============================================================================

CREATE DATABASE IF NOT EXISTS `ecommerce_db`
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
USE `ecommerce_db`;

-- ============================================================================
-- 一、销售域（会员 / 商品 / 订单 / 支付 / 退款）
-- ============================================================================

-- 1. 会员表（C端客户）
CREATE TABLE `member` (
  `id`               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '会员ID，代理主键',
  `member_no`        VARCHAR(32)  NOT NULL COMMENT '会员编号，业务唯一键，M+yyyyMMdd+6位序列',
  `nickname`         VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '昵称',
  `real_name`        VARCHAR(64)  DEFAULT NULL COMMENT '真实姓名',
  `phone`            VARCHAR(20)  NOT NULL COMMENT '手机号（同步数仓时脱敏）',
  `email`            VARCHAR(128) DEFAULT NULL COMMENT '邮箱',
  `gender`           TINYINT      NOT NULL DEFAULT 0 COMMENT '性别：0未知 1男 2女',
  `birthday`         DATE         DEFAULT NULL COMMENT '出生日期',
  `member_level`     TINYINT      NOT NULL DEFAULT 1 COMMENT '会员等级：1普通 2银卡 3金卡 4白金 5钻石',
  `register_channel` VARCHAR(32)  NOT NULL DEFAULT 'app' COMMENT '注册渠道：app/h5/mini/pc/offline',
  `province`         VARCHAR(32)  DEFAULT NULL COMMENT '省',
  `city`             VARCHAR(32)  DEFAULT NULL COMMENT '市',
  `district`         VARCHAR(32)  DEFAULT NULL COMMENT '区县',
  `register_time`    DATETIME     NOT NULL COMMENT '注册时间',
  `last_login_time`  DATETIME     DEFAULT NULL COMMENT '最近登录时间',
  `status`           TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0禁用 1正常 9注销',
  `is_deleted`       TINYINT      NOT NULL DEFAULT 0 COMMENT '逻辑删除：0否 1是',
  `created_at`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_member_no` (`member_no`),
  UNIQUE KEY `uk_phone` (`phone`),
  KEY `idx_register_time` (`register_time`),
  KEY `idx_updated_at` (`updated_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='会员表（C端客户）';

-- 2. 商品类目表（最多三级树）
CREATE TABLE `product_category` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '类目ID',
  `category_code` VARCHAR(32)  NOT NULL COMMENT '类目编码，业务唯一键',
  `category_name` VARCHAR(64)  NOT NULL COMMENT '类目名称',
  `parent_id`     BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '父类目ID，0=一级类目',
  `category_level` TINYINT     NOT NULL DEFAULT 1 COMMENT '层级：1/2/3',
  `is_leaf`       TINYINT      NOT NULL DEFAULT 0 COMMENT '是否叶子类目：0否 1是（商品只挂叶子）',
  `sort_order`    INT          NOT NULL DEFAULT 0 COMMENT '排序号',
  `status`        TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0停用 1启用',
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_category_code` (`category_code`),
  KEY `idx_parent_id` (`parent_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='商品类目表';

-- 3. 商品表（SPU）
CREATE TABLE `product` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '商品ID（SPU）',
  `product_no`   VARCHAR(32)  NOT NULL COMMENT '商品编号，业务唯一键，P+6位序列',
  `product_name` VARCHAR(200) NOT NULL COMMENT '商品名称',
  `category_id`  BIGINT UNSIGNED NOT NULL COMMENT '叶子类目ID -> product_category.id',
  `brand_name`   VARCHAR(64)  DEFAULT NULL COMMENT '品牌',
  `unit`         VARCHAR(16)  NOT NULL DEFAULT '件' COMMENT '计量单位',
  `weight_g`     INT          DEFAULT NULL COMMENT 'SPU参考重量（克）',
  `status`       TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0下架 1上架',
  `is_deleted`   TINYINT      NOT NULL DEFAULT 0 COMMENT '逻辑删除：0否 1是',
  `created_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_product_no` (`product_no`),
  KEY `idx_category_id` (`category_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='商品表（SPU）';

-- 4. 商品SKU表（交易/库存都挂在SKU上）
CREATE TABLE `product_sku` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT 'SKU ID',
  `product_id`  BIGINT UNSIGNED NOT NULL COMMENT '所属SPU -> product.id',
  `sku_code`    VARCHAR(32)  NOT NULL COMMENT 'SKU编码，业务唯一键',
  `sku_name`    VARCHAR(200) NOT NULL COMMENT 'SKU名称（SPU名+规格）',
  `spec_json`   JSON         DEFAULT NULL COMMENT '规格，如 {"颜色":"黑","尺码":"XL"}',
  `barcode`     VARCHAR(64)  DEFAULT NULL COMMENT '条形码',
  `sale_price`  DECIMAL(12,2) NOT NULL COMMENT '标准售价',
  `cost_price`  DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '成本价（毛利分析用）',
  `weight_g`    INT          NOT NULL DEFAULT 0 COMMENT '重量（克），物流计费用',
  `status`      TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0停用 1启用',
  `is_deleted`  TINYINT      NOT NULL DEFAULT 0 COMMENT '逻辑删除：0否 1是',
  `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_sku_code` (`sku_code`),
  KEY `idx_product_id` (`product_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='商品SKU表';

-- 5. 销售订单主表
CREATE TABLE `sales_order` (
  `id`               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '订单ID',
  `order_no`         VARCHAR(32)  NOT NULL COMMENT '订单号，SO+yyyyMMdd+6位序列',
  `member_id`        BIGINT UNSIGNED NOT NULL COMMENT '下单会员 -> member.id',
  `order_channel`    VARCHAR(32)  NOT NULL DEFAULT 'app' COMMENT '下单渠道：app/h5/mini/pc/offline',
  `order_status`     TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0待支付 1已支付 2待发货 3已发货 4已完成 5已取消 6退款中',
  `order_time`       DATETIME     NOT NULL COMMENT '下单时间',
  `pay_time`         DATETIME     DEFAULT NULL COMMENT '支付时间',
  `ship_time`        DATETIME     DEFAULT NULL COMMENT '发货时间',
  `finish_time`      DATETIME     DEFAULT NULL COMMENT '完成时间（确认收货）',
  `cancel_time`      DATETIME     DEFAULT NULL COMMENT '取消时间',
  `total_amount`     DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '商品总金额',
  `discount_amount`  DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '优惠金额',
  `freight_amount`   DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '运费',
  `pay_amount`       DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '实付金额=商品总额-优惠+运费',
  `receiver_name`    VARCHAR(64)  NOT NULL COMMENT '收货人姓名',
  `receiver_phone`   VARCHAR(20)  NOT NULL COMMENT '收货人电话（同步数仓时脱敏）',
  `receiver_province` VARCHAR(32) NOT NULL COMMENT '收货省',
  `receiver_city`    VARCHAR(32)  NOT NULL COMMENT '收货市',
  `receiver_district` VARCHAR(32) DEFAULT NULL COMMENT '收货区县',
  `receiver_address` VARCHAR(255) NOT NULL COMMENT '收货详细地址',
  `warehouse_id`     BIGINT UNSIGNED DEFAULT NULL COMMENT '发货仓 -> warehouse.id',
  `salesperson_id`   BIGINT UNSIGNED DEFAULT NULL COMMENT '销售员 -> employee.id（线下/大客户单），NULL=纯线上自助单',
  `remark`           VARCHAR(255) DEFAULT NULL COMMENT '订单备注',
  `is_deleted`       TINYINT      NOT NULL DEFAULT 0 COMMENT '逻辑删除：0否 1是',
  `created_at`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_order_no` (`order_no`),
  KEY `idx_member_id` (`member_id`),
  KEY `idx_order_time` (`order_time`),
  KEY `idx_order_status` (`order_status`),
  KEY `idx_salesperson_id` (`salesperson_id`),
  KEY `idx_updated_at` (`updated_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='销售订单主表';

-- 6. 销售订单明细表
CREATE TABLE `sales_order_item` (
  `id`              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '明细ID',
  `order_id`        BIGINT UNSIGNED NOT NULL COMMENT '订单ID -> sales_order.id',
  `order_no`        VARCHAR(32)  NOT NULL COMMENT '订单号冗余（方便按单号直查/抽取）',
  `sku_id`          BIGINT UNSIGNED NOT NULL COMMENT 'SKU -> product_sku.id',
  `product_name`    VARCHAR(200) NOT NULL COMMENT '商品名称快照',
  `sku_spec`        VARCHAR(255) DEFAULT NULL COMMENT '规格快照，如 颜色:黑;尺码:XL',
  `quantity`        INT UNSIGNED NOT NULL COMMENT '购买数量',
  `sale_price`      DECIMAL(12,2) NOT NULL COMMENT '成交单价快照',
  `discount_amount` DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '行优惠金额',
  `item_amount`     DECIMAL(12,2) NOT NULL COMMENT '行金额=单价*数量-行优惠',
  `refund_status`   TINYINT      NOT NULL DEFAULT 0 COMMENT '退款状态：0无 1退款中 2已部分退 3已全退',
  `refund_amount`   DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '累计已退金额',
  `created_at`      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_order_sku` (`order_id`, `sku_id`),
  KEY `idx_order_no` (`order_no`),
  KEY `idx_sku_id` (`sku_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='销售订单明细表';

-- 7. 支付流水表
CREATE TABLE `payment_record` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '支付流水ID',
  `pay_no`      VARCHAR(32)  NOT NULL COMMENT '支付单号，PA+yyyyMMdd+6位序列',
  `order_id`    BIGINT UNSIGNED NOT NULL COMMENT '订单ID -> sales_order.id',
  `order_no`    VARCHAR(32)  NOT NULL COMMENT '订单号冗余',
  `member_id`   BIGINT UNSIGNED NOT NULL COMMENT '付款会员 -> member.id',
  `pay_channel` VARCHAR(32)  NOT NULL COMMENT '支付渠道：alipay/wechat/unionpay/balance/cod',
  `pay_amount`  DECIMAL(12,2) NOT NULL COMMENT '支付金额',
  `pay_status`  TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0待支付 1成功 2失败 3已全额退款',
  `trade_no`    VARCHAR(64)  DEFAULT NULL COMMENT '第三方渠道交易号',
  `pay_time`    DATETIME     DEFAULT NULL COMMENT '支付成功时间',
  `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_pay_no` (`pay_no`),
  KEY `idx_order_id` (`order_id`),
  KEY `idx_member_id` (`member_id`),
  KEY `idx_pay_time` (`pay_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='支付流水表';

-- 8. 退款单表
CREATE TABLE `refund_order` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '退款单ID',
  `refund_no`     VARCHAR(32)  NOT NULL COMMENT '退款单号，RF+yyyyMMdd+6位序列',
  `order_id`      BIGINT UNSIGNED NOT NULL COMMENT '订单ID -> sales_order.id',
  `order_no`      VARCHAR(32)  NOT NULL COMMENT '订单号冗余',
  `order_item_id` BIGINT UNSIGNED DEFAULT NULL COMMENT '订单明细ID（行级退款），NULL=整单退',
  `member_id`     BIGINT UNSIGNED NOT NULL COMMENT '会员 -> member.id',
  `refund_type`   TINYINT      NOT NULL DEFAULT 1 COMMENT '类型：1仅退款 2退货退款',
  `refund_amount` DECIMAL(12,2) NOT NULL COMMENT '退款金额',
  `reason`        VARCHAR(255) DEFAULT NULL COMMENT '退款原因',
  `status`        TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0已申请 1已同意 2已退款 3已拒绝 4已撤销',
  `apply_time`    DATETIME     NOT NULL COMMENT '申请时间',
  `audit_time`    DATETIME     DEFAULT NULL COMMENT '审核时间',
  `refund_time`   DATETIME     DEFAULT NULL COMMENT '退款到账时间',
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_refund_no` (`refund_no`),
  KEY `idx_order_id` (`order_id`),
  KEY `idx_member_id` (`member_id`),
  KEY `idx_apply_time` (`apply_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='退款单表';

-- ============================================================================
-- 二、物流库存域（仓库 / 库存 / 出入库流水 / 发货 / 轨迹）
-- ============================================================================

-- 9. 仓库表
CREATE TABLE `warehouse` (
  `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '仓库ID',
  `warehouse_code` VARCHAR(32)  NOT NULL COMMENT '仓库编码，业务唯一键，如 WH-EAST-01',
  `warehouse_name` VARCHAR(64)  NOT NULL COMMENT '仓库名称',
  `warehouse_type` TINYINT      NOT NULL DEFAULT 1 COMMENT '类型：1中心仓 2区域仓 3前置仓 4供应商仓（直发）',
  `province`       VARCHAR(32)  NOT NULL COMMENT '省',
  `city`           VARCHAR(32)  NOT NULL COMMENT '市',
  `address`        VARCHAR(255) DEFAULT NULL COMMENT '详细地址',
  `contact_name`   VARCHAR(64)  DEFAULT NULL COMMENT '联系人',
  `contact_phone`  VARCHAR(20)  DEFAULT NULL COMMENT '联系电话',
  `status`         TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0停用 1启用',
  `created_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_warehouse_code` (`warehouse_code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='仓库表';

-- 10. 库存余额表（仓库×SKU 现存量，一仓一SKU一行）
CREATE TABLE `inventory` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
  `warehouse_id` BIGINT UNSIGNED NOT NULL COMMENT '仓库 -> warehouse.id',
  `sku_id`       BIGINT UNSIGNED NOT NULL COMMENT 'SKU -> product_sku.id',
  `qty_on_hand`  INT          NOT NULL DEFAULT 0 COMMENT '在库数量',
  `qty_locked`   INT          NOT NULL DEFAULT 0 COMMENT '锁定数量（已支付未出库）',
  `qty_available` INT         NOT NULL DEFAULT 0 COMMENT '可用数量=在库-锁定',
  `safety_stock` INT          NOT NULL DEFAULT 0 COMMENT '安全库存（补货预警线）',
  `version`      INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '乐观锁版本号',
  `created_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_wh_sku` (`warehouse_id`, `sku_id`),
  KEY `idx_sku_id` (`sku_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='库存余额表（仓库×SKU快照）';

-- 11. 库存出入库流水表（每次库存变动一行，数仓库存事实表来源）
CREATE TABLE `inventory_transaction` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '流水ID',
  `warehouse_id` BIGINT UNSIGNED NOT NULL COMMENT '仓库 -> warehouse.id',
  `sku_id`       BIGINT UNSIGNED NOT NULL COMMENT 'SKU -> product_sku.id',
  `txn_type`     TINYINT      NOT NULL COMMENT '类型：1采购入库 2销售出库 3退货入库 4盘盈 5盘亏 6调拨出 7调拨入',
  `direction`    TINYINT      NOT NULL COMMENT '方向：1入 2出',
  `quantity`     INT UNSIGNED NOT NULL COMMENT '变动数量（正数）',
  `before_qty`   INT          NOT NULL COMMENT '变动前在库数量',
  `after_qty`    INT          NOT NULL COMMENT '变动后在库数量',
  `ref_order_no` VARCHAR(32)  DEFAULT NULL COMMENT '关联单号（订单号/发货单号/采购单号/盘点单号）',
  `operator_id`  BIGINT UNSIGNED DEFAULT NULL COMMENT '操作人 -> employee.id',
  `txn_time`     DATETIME     NOT NULL COMMENT '业务发生时间',
  `created_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  KEY `idx_wh_sku_time` (`warehouse_id`, `sku_id`, `txn_time`),
  KEY `idx_txn_time` (`txn_time`),
  KEY `idx_ref_order_no` (`ref_order_no`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='库存出入库流水表';

-- 12. 发货单表
CREATE TABLE `shipment` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '发货单ID',
  `shipment_no`   VARCHAR(32)  NOT NULL COMMENT '发货单号，SH+yyyyMMdd+6位序列',
  `order_id`      BIGINT UNSIGNED NOT NULL COMMENT '订单ID -> sales_order.id',
  `order_no`      VARCHAR(32)  NOT NULL COMMENT '订单号冗余',
  `warehouse_id`  BIGINT UNSIGNED NOT NULL COMMENT '发货仓 -> warehouse.id',
  `carrier_code`  VARCHAR(32)  DEFAULT NULL COMMENT '承运商：sf/zto/yto/yunda/jd/ems',
  `tracking_no`   VARCHAR(64)  DEFAULT NULL COMMENT '运单号',
  `ship_status`   TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0待出库 1已拣货 2已打包 3已出库 4运输中 5已签收 6签收失败',
  `freight_amount` DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '物流费用',
  `receiver_name`  VARCHAR(64)  NOT NULL COMMENT '收货人',
  `receiver_phone` VARCHAR(20)  NOT NULL COMMENT '收货电话（同步数仓时脱敏）',
  `receiver_address` VARCHAR(255) NOT NULL COMMENT '收货地址快照（省市区+详址）',
  `ship_time`     DATETIME     DEFAULT NULL COMMENT '出库发货时间',
  `sign_time`     DATETIME     DEFAULT NULL COMMENT '签收时间',
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_shipment_no` (`shipment_no`),
  KEY `idx_order_id` (`order_id`),
  KEY `idx_tracking_no` (`tracking_no`),
  KEY `idx_ship_time` (`ship_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='发货单表';

-- 13. 物流轨迹表（一单多节点）
CREATE TABLE `logistics_tracking` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '轨迹ID',
  `shipment_id` BIGINT UNSIGNED NOT NULL COMMENT '发货单ID -> shipment.id',
  `tracking_no` VARCHAR(64)  NOT NULL COMMENT '运单号冗余',
  `node_time`   DATETIME     NOT NULL COMMENT '节点发生时间',
  `node_status` TINYINT      NOT NULL COMMENT '节点状态：1已揽收 2运输中 3派送中 4已签收 5异常',
  `node_desc`   VARCHAR(255) NOT NULL COMMENT '节点描述，如【杭州转运中心】已发出',
  `node_location` VARCHAR(128) DEFAULT NULL COMMENT '节点地点',
  `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  KEY `idx_shipment_id` (`shipment_id`),
  KEY `idx_tracking_no` (`tracking_no`),
  KEY `idx_node_time` (`node_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='物流轨迹表';

-- ============================================================================
-- 三、人事域（部门 / 岗位 / 员工 / 考勤 / 薪酬）
-- ============================================================================

-- 14. 部门表（树形）
CREATE TABLE `department` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '部门ID',
  `dept_code`     VARCHAR(32)  NOT NULL COMMENT '部门编码，业务唯一键',
  `dept_name`     VARCHAR(64)  NOT NULL COMMENT '部门名称',
  `parent_id`     BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '父部门ID，0=一级部门',
  `dept_path`     VARCHAR(255) NOT NULL DEFAULT '/' COMMENT 'ID路径，如 /1/5/12/（数仓做层级汇总用）',
  `leader_emp_id` BIGINT UNSIGNED DEFAULT NULL COMMENT '负责人 -> employee.id',
  `sort_order`    INT          NOT NULL DEFAULT 0 COMMENT '排序号',
  `status`        TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0停用 1启用',
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_dept_code` (`dept_code`),
  KEY `idx_parent_id` (`parent_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='部门表';

-- 15. 岗位表
CREATE TABLE `position` (
  `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '岗位ID',
  `position_code`  VARCHAR(32)  NOT NULL COMMENT '岗位编码，业务唯一键',
  `position_name`  VARCHAR(64)  NOT NULL COMMENT '岗位名称',
  `dept_id`        BIGINT UNSIGNED NOT NULL COMMENT '所属部门 -> department.id',
  `position_family` VARCHAR(32) NOT NULL DEFAULT '职能' COMMENT '岗位序列：技术/销售/供应链/客服/职能',
  `position_level` VARCHAR(16)  DEFAULT NULL COMMENT '职级，如 P4/P5/M1',
  `status`         TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0停用 1启用',
  `created_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_position_code` (`position_code`),
  KEY `idx_dept_id` (`dept_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='岗位表';

-- 16. 员工表
CREATE TABLE `employee` (
  `id`                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '员工ID',
  `emp_no`            VARCHAR(32)  NOT NULL COMMENT '工号，业务唯一键，如 E00001',
  `emp_name`          VARCHAR(64)  NOT NULL COMMENT '姓名',
  `gender`            TINYINT      NOT NULL DEFAULT 0 COMMENT '性别：0未知 1男 2女',
  `birthday`          DATE         DEFAULT NULL COMMENT '出生日期',
  `id_card_no`        VARCHAR(32)  DEFAULT NULL COMMENT '身份证号（同步数仓时脱敏）',
  `phone`             VARCHAR(20)  DEFAULT NULL COMMENT '手机号',
  `email`             VARCHAR(128) DEFAULT NULL COMMENT '邮箱',
  `dept_id`           BIGINT UNSIGNED NOT NULL COMMENT '部门 -> department.id',
  `position_id`       BIGINT UNSIGNED NOT NULL COMMENT '岗位 -> position.id',
  `direct_manager_id` BIGINT UNSIGNED DEFAULT NULL COMMENT '直属上级 -> employee.id',
  `hire_date`         DATE         NOT NULL COMMENT '入职日期',
  `regular_date`      DATE         DEFAULT NULL COMMENT '转正日期',
  `leave_date`        DATE         DEFAULT NULL COMMENT '离职日期',
  `emp_status`        TINYINT      NOT NULL DEFAULT 1 COMMENT '在职状态：1试用期 2正式 3已离职',
  `work_city`         VARCHAR(32)  DEFAULT NULL COMMENT '工作城市',
  `education`         TINYINT      DEFAULT NULL COMMENT '学历：1高中及以下 2大专 3本科 4硕士 5博士',
  `recruit_channel`   VARCHAR(32)  DEFAULT NULL COMMENT '招聘渠道：猎聘/内推/招聘网站/校招',
  `is_deleted`        TINYINT      NOT NULL DEFAULT 0 COMMENT '逻辑删除：0否 1是',
  `created_at`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_emp_no` (`emp_no`),
  KEY `idx_dept_id` (`dept_id`),
  KEY `idx_emp_status` (`emp_status`),
  KEY `idx_hire_date` (`hire_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='员工表';

-- 17. 考勤记录表（人×天一行）
CREATE TABLE `attendance_record` (
  `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '考勤ID',
  `emp_id`         BIGINT UNSIGNED NOT NULL COMMENT '员工 -> employee.id',
  `attend_date`    DATE         NOT NULL COMMENT '考勤日期',
  `check_in_time`  DATETIME     DEFAULT NULL COMMENT '上班打卡时间',
  `check_out_time` DATETIME     DEFAULT NULL COMMENT '下班打卡时间',
  `attend_status`  TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：1正常 2迟到 3早退 4旷工 5请假 6出差',
  `late_minutes`   INT          NOT NULL DEFAULT 0 COMMENT '迟到分钟数',
  `work_hours`     DECIMAL(4,1) NOT NULL DEFAULT 0.0 COMMENT '工时（小时）',
  `overtime_hours` DECIMAL(4,1) NOT NULL DEFAULT 0.0 COMMENT '加班工时',
  `created_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_emp_date` (`emp_id`, `attend_date`),
  KEY `idx_attend_date` (`attend_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='考勤记录表';

-- 18. 薪酬发放表（人×月一行，明细到项）
CREATE TABLE `payroll` (
  `id`                   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '薪酬记录ID',
  `pay_month`            CHAR(7)      NOT NULL COMMENT '薪资月份，格式 yyyy-MM',
  `emp_id`               BIGINT UNSIGNED NOT NULL COMMENT '员工 -> employee.id',
  `emp_no`               VARCHAR(32)  NOT NULL COMMENT '工号冗余',
  `dept_id`              BIGINT UNSIGNED NOT NULL COMMENT '部门冗余（人力成本按部门汇总用）',
  `base_salary`          DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '基本工资',
  `position_salary`      DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '岗位工资',
  `performance_salary`   DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '绩效工资',
  `bonus`                DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '奖金',
  `overtime_pay`         DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '加班费',
  `allowance`            DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '补贴（餐补/交通等）',
  `gross_pay`            DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '应发合计',
  `social_insurance`     DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '社保个人部分',
  `housing_fund`         DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '公积金个人部分',
  `income_tax`           DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '个人所得税',
  `deduction`            DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '其他扣款（考勤扣款等）',
  `net_pay`              DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '实发工资=应发-社保-公积金-个税-扣款',
  `pay_status`           TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0待发放 1已发放',
  `pay_date`             DATE         DEFAULT NULL COMMENT '发放日期',
  `created_at`           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`           DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_month_emp` (`pay_month`, `emp_id`),
  KEY `idx_emp_id` (`emp_id`),
  KEY `idx_dept_id` (`dept_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='薪酬发放表';

-- ============================================================================
-- 四、财务域（科目 / 资金账户 / 凭证 / 结算 / 发票 / 报销）
-- ============================================================================

-- 19. 会计科目表
CREATE TABLE `chart_of_accounts` (
  `id`                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '科目ID',
  `subject_code`      VARCHAR(32)  NOT NULL COMMENT '科目编码，如 1001/1122/6001',
  `subject_name`      VARCHAR(64)  NOT NULL COMMENT '科目名称，如 库存现金/应收账款/主营业务收入',
  `parent_code`       VARCHAR(32)  DEFAULT NULL COMMENT '上级科目编码',
  `subject_type`      TINYINT      NOT NULL COMMENT '类别：1资产 2负债 3所有者权益 4成本 5损益',
  `balance_direction` TINYINT      NOT NULL COMMENT '余额方向：1借 2贷',
  `subject_level`     TINYINT      NOT NULL DEFAULT 1 COMMENT '科目级次：1/2/3',
  `is_leaf`           TINYINT      NOT NULL DEFAULT 1 COMMENT '是否明细科目：0否 1是（凭证只挂明细科目）',
  `status`            TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0停用 1启用',
  `created_at`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_subject_code` (`subject_code`),
  KEY `idx_parent_code` (`parent_code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='会计科目表';

-- 20. 资金账户表（银行账户/现金/第三方支付账户）
CREATE TABLE `fin_account` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '账户ID',
  `account_code` VARCHAR(32)  NOT NULL COMMENT '账户编码，业务唯一键',
  `account_name` VARCHAR(64)  NOT NULL COMMENT '账户名称',
  `account_type` TINYINT      NOT NULL COMMENT '类型：1银行存款 2现金 3支付宝 4微信 5平台余额',
  `bank_name`    VARCHAR(64)  DEFAULT NULL COMMENT '开户行',
  `account_no`   VARCHAR(64)  DEFAULT NULL COMMENT '银行账号/商户号（同步数仓时脱敏）',
  `currency`     CHAR(3)      NOT NULL DEFAULT 'CNY' COMMENT '币种',
  `balance`      DECIMAL(14,2) NOT NULL DEFAULT 0.00 COMMENT '账户余额',
  `status`       TINYINT      NOT NULL DEFAULT 1 COMMENT '状态：0冻结 1正常',
  `created_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_account_code` (`account_code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='资金账户表';

-- 21. 记账凭证主表
CREATE TABLE `finance_voucher` (
  `id`               BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '凭证ID',
  `voucher_no`       VARCHAR(32)  NOT NULL COMMENT '凭证号：记-yyyyMM-4位序列，如 记-202612-0001',
  `voucher_date`     DATE         NOT NULL COMMENT '凭证日期',
  `fiscal_period`    CHAR(6)      NOT NULL COMMENT '会计期间 yyyyMM',
  `biz_type`         VARCHAR(32)  NOT NULL DEFAULT 'other' COMMENT '业务类型：sales/refund/expense/payroll/settlement/purchase/other',
  `summary`          VARCHAR(255) NOT NULL COMMENT '凭证摘要',
  `total_debit`      DECIMAL(14,2) NOT NULL DEFAULT 0.00 COMMENT '借方合计',
  `total_credit`     DECIMAL(14,2) NOT NULL DEFAULT 0.00 COMMENT '贷方合计（借贷必相等）',
  `source_no`        VARCHAR(32)  DEFAULT NULL COMMENT '来源单号（结算单/报销单/订单号），业财追溯用',
  `attachment_count` INT          NOT NULL DEFAULT 0 COMMENT '附件张数',
  `maker_id`         BIGINT UNSIGNED DEFAULT NULL COMMENT '制单人 -> employee.id',
  `auditor_id`       BIGINT UNSIGNED DEFAULT NULL COMMENT '审核人 -> employee.id',
  `voucher_status`   TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0草稿 1已过账 2已审核 3已作废',
  `created_at`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_voucher_no` (`voucher_no`),
  KEY `idx_fiscal_period` (`fiscal_period`),
  KEY `idx_voucher_date` (`voucher_date`),
  KEY `idx_source_no` (`source_no`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='记账凭证主表';

-- 22. 记账凭证分录表（一凭证多分录）
CREATE TABLE `finance_voucher_entry` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '分录ID',
  `voucher_id`   BIGINT UNSIGNED NOT NULL COMMENT '凭证ID -> finance_voucher.id',
  `entry_seq`    SMALLINT     NOT NULL DEFAULT 1 COMMENT '分录序号',
  `subject_code` VARCHAR(32)  NOT NULL COMMENT '科目编码 -> chart_of_accounts.subject_code',
  `subject_name` VARCHAR(64)  NOT NULL COMMENT '科目名称快照',
  `summary`      VARCHAR(255) DEFAULT NULL COMMENT '分录摘要',
  `direction`    TINYINT      NOT NULL COMMENT '方向：1借 2贷',
  `amount`       DECIMAL(14,2) NOT NULL COMMENT '金额（正数）',
  `dept_id`      BIGINT UNSIGNED DEFAULT NULL COMMENT '成本中心（部门）-> department.id',
  `created_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  KEY `idx_voucher_id` (`voucher_id`),
  KEY `idx_subject_code` (`subject_code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='记账凭证分录表';

-- 23. 渠道结算对账表（支付宝/微信/平台账期结算）
CREATE TABLE `settlement_record` (
  `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '结算单ID',
  `settle_no`      VARCHAR(32)  NOT NULL COMMENT '结算单号，ST+yyyyMMdd+4位序列',
  `settle_channel` VARCHAR(32)  NOT NULL COMMENT '结算渠道：alipay/wechat/tmall/jd/douyin',
  `settle_period`  VARCHAR(20)  NOT NULL COMMENT '结算周期，如 202612 或 20261201-20261215',
  `start_date`     DATE         NOT NULL COMMENT '账期开始日',
  `end_date`       DATE         NOT NULL COMMENT '账期结束日',
  `order_count`    INT          NOT NULL DEFAULT 0 COMMENT '结算订单数',
  `gross_amount`   DECIMAL(14,2) NOT NULL DEFAULT 0.00 COMMENT '成交金额',
  `fee_amount`     DECIMAL(14,2) NOT NULL DEFAULT 0.00 COMMENT '渠道手续费',
  `refund_amount`  DECIMAL(14,2) NOT NULL DEFAULT 0.00 COMMENT '退款金额',
  `net_amount`     DECIMAL(14,2) NOT NULL DEFAULT 0.00 COMMENT '应结净额=成交-手续费-退款',
  `account_id`     BIGINT UNSIGNED DEFAULT NULL COMMENT '入账资金账户 -> fin_account.id',
  `settle_status`  TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0待对账 1已对账 2已入账 3有差异',
  `settle_date`    DATE         DEFAULT NULL COMMENT '实际入账日期',
  `created_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_settle_no` (`settle_no`),
  KEY `idx_settle_period` (`settle_period`),
  KEY `idx_settle_channel` (`settle_channel`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='渠道结算对账表';

-- 24. 发票表
CREATE TABLE `invoice` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '发票记录ID',
  `invoice_no`   VARCHAR(32)  NOT NULL COMMENT '发票号码',
  `invoice_code` VARCHAR(32)  DEFAULT NULL COMMENT '发票代码（数电票可空）',
  `order_id`     BIGINT UNSIGNED NOT NULL COMMENT '订单ID -> sales_order.id',
  `order_no`     VARCHAR(32)  NOT NULL COMMENT '订单号冗余',
  `member_id`    BIGINT UNSIGNED NOT NULL COMMENT '会员 -> member.id',
  `invoice_type` TINYINT      NOT NULL DEFAULT 1 COMMENT '类型：1电子普票 2纸质普票 3增值税专用发票',
  `title_type`   TINYINT      NOT NULL DEFAULT 1 COMMENT '抬头类型：1个人 2企业',
  `title_name`   VARCHAR(128) NOT NULL COMMENT '发票抬头',
  `tax_no`       VARCHAR(32)  DEFAULT NULL COMMENT '纳税人识别号（企业抬头必填）',
  `amount`       DECIMAL(12,2) NOT NULL COMMENT '不含税金额',
  `tax_rate`     DECIMAL(5,2) NOT NULL DEFAULT 13.00 COMMENT '税率%，如 13.00/9.00/6.00',
  `tax_amount`   DECIMAL(12,2) NOT NULL DEFAULT 0.00 COMMENT '税额',
  `total_amount` DECIMAL(12,2) NOT NULL COMMENT '价税合计',
  `status`       TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0待开 1已开 2已冲红',
  `issue_time`   DATETIME     DEFAULT NULL COMMENT '开票时间',
  `created_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_invoice_no` (`invoice_no`),
  KEY `idx_order_id` (`order_id`),
  KEY `idx_member_id` (`member_id`),
  KEY `idx_issue_time` (`issue_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='发票表';

-- 25. 费用报销单表
CREATE TABLE `expense_claim` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '报销单ID',
  `claim_no`      VARCHAR(32)  NOT NULL COMMENT '报销单号，EX+yyyyMMdd+6位序列',
  `emp_id`        BIGINT UNSIGNED NOT NULL COMMENT '报销人 -> employee.id',
  `dept_id`       BIGINT UNSIGNED NOT NULL COMMENT '部门冗余（费用归集用）',
  `expense_type`  VARCHAR(32)  NOT NULL COMMENT '费用类型：差旅/招待/办公/交通/培训/其他',
  `amount`        DECIMAL(12,2) NOT NULL COMMENT '报销金额',
  `reason`        VARCHAR(255) DEFAULT NULL COMMENT '事由说明',
  `invoice_count` INT          NOT NULL DEFAULT 0 COMMENT '附发票张数',
  `status`        TINYINT      NOT NULL DEFAULT 0 COMMENT '状态：0已提交 1部门已批 2财务已批 3已驳回 4已打款',
  `apply_date`    DATE         NOT NULL COMMENT '申请日期',
  `auditor_id`    BIGINT UNSIGNED DEFAULT NULL COMMENT '审批人 -> employee.id',
  `audit_date`    DATE         DEFAULT NULL COMMENT '审批日期',
  `pay_date`      DATE         DEFAULT NULL COMMENT '打款日期',
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（增量水位）',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_claim_no` (`claim_no`),
  KEY `idx_emp_id` (`emp_id`),
  KEY `idx_dept_id` (`dept_id`),
  KEY `idx_apply_date` (`apply_date`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='费用报销单表';

-- ============================== EOF =======================================
