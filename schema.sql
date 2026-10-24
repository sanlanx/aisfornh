-- 船舶档案与船舶轨迹的 MySQL 8.0 表结构。
-- 执行：mysql -u root -p < schema.sql
-- 所有时间都存 UTC。

CREATE DATABASE IF NOT EXISTS aisfornh
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE aisfornh;

-- 船舶档案：每艘船一行。船型只来自 HiFleet，IMO、尺寸来自 AIS 静态报文和 HiFleet。
CREATE TABLE IF NOT EXISTS vessel (
  mmsi               INT UNSIGNED      NOT NULL COMMENT '海上移动业务识别码，9 位，船的 AIS 唯一编号',
  imo                INT UNSIGNED      NULL     COMMENT '国际海事组织编号，7 位，小船和渔船通常没有',
  vessel_type        VARCHAR(16)       NULL     COMMENT '船型（货船/油轮/客船/拖船等），来自 HiFleet；unknown 为 HiFleet 收录但船型未知，空为查不到',
  length_m           DECIMAL(6,1)      NULL     COMMENT '船长（米）',
  width_m            DECIMAL(6,1)      NULL     COMMENT '船宽（米）',
  dwt                INT UNSIGNED      NULL     COMMENT '载重吨',
  flag_code          CHAR(2)           NULL     COMMENT '船旗国代码，如 CN、VN',
  flag_name          VARCHAR(32)       NULL     COMMENT '船旗国名称',
  first_seen_at      DATETIME(3)       NOT NULL COMMENT '首次收到这艘船报文的时间',
  last_seen_at       DATETIME(3)       NOT NULL COMMENT '最后收到这艘船报文的时间',
  updated_at         DATETIME(3)       NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
                                       ON UPDATE CURRENT_TIMESTAMP(3) COMMENT '记录更新时间',
  PRIMARY KEY (mmsi),
  KEY idx_imo (imo),
  KEY idx_vessel_type (vessel_type),
  KEY idx_last_seen (last_seen_at)
) ENGINE=InnoDB COMMENT='船舶档案';

-- 船舶轨迹点：每条位置报文一行。不加外键，因为位置报文常比档案先到。
CREATE TABLE IF NOT EXISTS vessel_position (
  id           BIGINT UNSIGNED   NOT NULL AUTO_INCREMENT COMMENT '自增编号',
  mmsi         INT UNSIGNED      NOT NULL COMMENT '海上移动业务识别码，对应 vessel.mmsi',
  reported_at  DATETIME(3)       NOT NULL COMMENT '报文时间，船发出这条位置的时间',
  received_at  DATETIME(3)       NOT NULL COMMENT '接收时间，本服务收到的时间',
  latitude     DECIMAL(9,6)      NOT NULL COMMENT '纬度',
  longitude    DECIMAL(9,6)      NOT NULL COMMENT '经度',
  sog          DECIMAL(4,1)      NULL     COMMENT '对地航速（节），无效为空',
  cog          DECIMAL(4,1)      NULL     COMMENT '对地航迹向（度），0 为正北，顺时针',
  heading      SMALLINT UNSIGNED NULL     COMMENT '船首向（度），无数据为空',
  nav_status   TINYINT UNSIGNED  NULL     COMMENT 'AIS 航行状态 0–15：0 在航、1 锚泊、5 系泊、7 捕捞中等',
  PRIMARY KEY (id),
  UNIQUE KEY uk_point (mmsi, reported_at),
  KEY idx_reported_at (reported_at)
) ENGINE=InnoDB COMMENT='船舶轨迹点';
