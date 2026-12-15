/*
 * -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2025 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * -------------------------------------------------------------------------
 */
// Copyright (c) Meta Platforms, Inc. and affiliates.
// This source code is licensed under the MIT license found in the
// LICENSE file in the root directory of this source tree.
use std::fs::File;
use std::io::{BufReader, Read};
use rustls::{Certificate, RootCertStore, PrivateKey, ClientConnection, StreamOwned};
use std::sync::Arc;
use std::net::TcpStream;
use std::net::ToSocketAddrs;
use std::path::PathBuf;
use std::io;
use rpassword::prompt_password;

use crate::error::{err, Result};
use clap::Parser;
use std::collections::HashSet;

use x509_parser::prelude::*;
use x509_parser::num_bigint::ToBigInt;
use std::fs::read_to_string;
use x509_parser::public_key::RSAPublicKey;
use x509_parser::der_parser::oid;
use num_bigint::BigUint;
use openssl::pkey::PKey;

// Make all the command modules accessible to this file.
mod commands;
mod error;
use commands::nputrace::NpuTraceConfig;
use commands::nputrace::NpuTraceOptions;
use commands::nputrace::NpuTraceTriggerConfig;
use commands::npumonitor::NpuMonitorConfig;
use commands::path::PathUtils;
use commands::utils;
use commands::*;

/// Instructions on adding a new Dyno CLI command:
///
/// 1. Add a new variant to the `Command` enum.
///    Please include a description of the command and, if applicable, its flags/subcommands.
///
/// 2. Create a new file for the command's implementation in the commands/ directory (ie
///    commands/status.rs). This new file is where the command should be implemented.
///    Make the new command's module accessible from this file by adding
///    a new line with `pub mod <newfile>;` to commands/mod.rs.
///
///
/// 3. Add a branch to the match statement in main() to handle the new enum variant (from step 1).
///    From here, invoke the handling logic defined in the new file (from step 2). In an effort to keep
///    the command dispatching logic clear and concise, please keep the code in the match branch to a minimum.

const DYNO_PORT: u16 = 1778;
const MIN_RSA_KEY_LENGTH: u64 = 3072; // 最小 RSA 密钥长度（位）
const MAX_SIZE: usize = 1024;
const NO_CERTS_MODE: &str = "NO_CERTS";

#[derive(Debug, Parser)]
#[command(author, version, about, long_about = None)]
struct Opts {
    #[arg(long, default_value = "localhost")]
    hostname: String,
    #[arg(long, default_value_t = DYNO_PORT)]
    port: u16,
    #[arg(long, default_value = NO_CERTS_MODE)]
    certs_dir: String,
    #[command(subcommand)]
    cmd: Command,
}

fn validate_string_max_len(s: &str) -> std::result::Result<String, String> {
    if s.len() > MAX_SIZE {
        return Err(format!("The input string is too long, max allowed: {}", MAX_SIZE));
    }
    Ok(s.to_string())
}

// Values are embedded in the newline separated `key=value` config string. A
// backslash or control character would let the value forge additional config
// entries once the newlines are escaped for transport, so reject them early.
fn validate_config_value(s: &str) -> std::result::Result<String, String> {
    validate_string_max_len(s)?;
    if let Some(invalid) = s.chars().find(|c| *c == '\\' || c.is_control()) {
        return Err(format!("The value contains invalid character: {:?}", invalid));
    }
    Ok(s.to_string())
}

const ALLOWED_VALUES: &[&str] = &["Marker", "Kernel", "API", "Hccl", "Memory", "MemSet", "MemCpy", "Communication",
    "AclAPI", "NodeAPI", "RuntimeAPI"];

fn parse_mspti_activity_kinds(src: &str)  -> std::result::Result<String, String>{
    validate_string_max_len(src)?;
    let allowed_values: HashSet<&str> = ALLOWED_VALUES.iter().cloned().collect();

    let kinds: Vec<&str> = src.split(',').map(|s| s.trim()).collect();

    for kind in &kinds {
        if !allowed_values.contains(kind) {
            return Err(format!("unsupported activity kind '{}', expected one of {:?}", kind, allowed_values));
        }
    }

    Ok(src.to_string())
}

const ALLOWED_HOST_SYSTEM_VALUES: &[&str] = &["cpu", "mem", "disk", "network", "osrt"];

fn parse_host_sys(src: &str) -> std::result::Result<String, String>{
    if src == "None" {
        return Ok(src.to_string());
    }
    validate_string_max_len(src)?;
    let allowed_host_sys_values: HashSet<&str> = ALLOWED_HOST_SYSTEM_VALUES.iter().cloned().collect();

    let host_systems: Vec<&str> = src.split(',').map(|s| s.trim()).collect();

    for host_system in &host_systems {
        if !allowed_host_sys_values.contains(host_system) {
            return Err(format!("unsupported host system '{}', expected one of {:?}", host_system,
            allowed_host_sys_values));
        }
    }
    let result = host_systems.join(",");
    Ok(result)
}

const INSTANT_START_STEP: i64 = -1;   // nputrace子命令，表示从下个step开启采集任务

fn parse_start_step(src: &str) -> std::result::Result<i64, String> {
    let start_step = src.trim().parse::<i64>().map_err(|e| format!("{}", e))?;
    if start_step < INSTANT_START_STEP {
        return Err(format!("Must be non-negative integer or {}", INSTANT_START_STEP));
    }
    Ok(start_step)
}

fn parse_iterations(src: &str) -> std::result::Result<i64, String> {
    let iterations = src.trim().parse::<i64>().map_err(|e| format!("{}", e))?;
    if iterations <= 0 {
        return Err("Must be a positive integer".to_string());
    }
    Ok(iterations)
}

fn default_aic_metrics(profiler_level: &str) -> &'static str {
    match profiler_level {
        "Level1" | "Level2" => "PipeUtilization",
        _ => "AiCoreNone",
    }
}

fn resolve_aic_metrics(profiler_level: &str, aic_metrics: Option<String>) -> String {
    aic_metrics.unwrap_or_else(|| default_aic_metrics(profiler_level).to_string())
}

fn parse_duration(src: &str) -> std::result::Result<f32, String> {
    let duration = src.trim().parse::<f32>().map_err(|e| format!("{}", e))?;
    if duration < 0.0 {
        return Err("Must be a non-negative number".to_string());
    }
    Ok(duration)
}

fn parse_i32_in_range(src: &str, min: i32, max: i32) -> std::result::Result<i32, String> {
    validate_string_max_len(src)?;
    let value = src.trim().parse::<i32>().map_err(|e| format!("{}", e))?;
    if value < min || value > max {
        return Err(format!("Must be an integer in [{}, {}]", min, max));
    }
    Ok(value)
}

fn parse_json_rotate_log_lines(src: &str) -> std::result::Result<String, String> {
    if src.trim().is_empty() {
        return Ok(String::new());
    }
    parse_i32_in_range(src, 100, 500000)?;
    Ok(src.trim().to_string())
}

fn parse_json_rotate_log_files(src: &str) -> std::result::Result<String, String> {
    if src.trim().is_empty() {
        return Ok(String::new());
    }
    validate_string_max_len(src)?;
    let value = src.trim().parse::<i32>().map_err(|e| format!("{}", e))?;
    if value == -1 || value >= 2 {
        return Ok(src.trim().to_string());
    }
    Err("Must be -1 or an integer greater than or equal to 2".to_string())
}

fn parse_comma_separated_integers(src: &str) -> std::result::Result<String, String> {
    validate_string_max_len(src)?;

    let values: Vec<&str> = src.split(',').map(|s| s.trim()).collect();
    if values.is_empty() || values.iter().any(|value| value.is_empty()) {
        return Err("must be a comma-separated list of integers".to_string());
    }

    for value in &values {
        value
            .parse::<i64>()
            .map_err(|_| format!("invalid integer value '{}'", value))?;
    }

    Ok(values.join(","))
}

#[derive(Debug, Parser)]
enum Command {
    /// Check the status of a dynolog process
    Status,
    /// Check the version of a dynolog process
    Version,
    /// Capture nputrace. Subcommand functions aligned with Ascend Torch Profiler.
    Nputrace {
        /// Job id of the application to trace.
        #[clap(long, default_value_t = 0)]
        job_id: u64,
        /// List of pids to capture trace for (comma separated).
        #[clap(long, value_parser = validate_string_max_len, default_value = "0")]
        pids: String,
        /// Training iterations to collect.
        #[clap(long, value_parser = parse_iterations, allow_negative_numbers = true)]
        iterations: i64,
        /// Log file for trace.
        #[clap(long)]
        log_file: String,
        /// Number of steps to start profile, -1 means start from next step.
        #[clap(long, value_parser = parse_start_step, allow_negative_numbers = true)]
        start_step: i64,
        /// Max number of processes to profile.
        #[clap(long, default_value_t = 3)]
        process_limit: u32,
        /// Whether to record PyTorch operator input shapes and types.
        #[clap(long, action)]
        record_shapes: bool,
        /// Whether to profile PyTorch memory.
        #[clap(long, action)]
        profile_memory: bool,
        /// Whether to profile the Python call stack in trace.
        #[clap(long, action)]
        with_stack: bool,
        /// Annotate operators with analytical flops.
        #[clap(long, action)]
        with_flops: bool,
        /// Whether to profile PyTorch operator modules in traces.
        #[clap(long, action)]
        with_modules: bool,
        /// The scope of the profile's events.
        #[clap(long, value_parser = ["CPU,NPU", "NPU,CPU", "CPU", "NPU"], default_value = "CPU,NPU")]
        activities: String,
        /// Profiler level.
        #[clap(long, value_parser = ["Level0", "Level1", "Level2", "Level_none"], default_value = "Level0")]
        profiler_level: String,
        /// AIC metrics. Defaults to PipeUtilization for Level1/Level2,
        /// and AiCoreNone for Level0/Level_none.
        #[clap(long, value_parser = ["AiCoreNone", "PipeUtilization", "ArithmeticUtilization", "Memory", "MemoryL0", "ResourceConflictRatio", "MemoryUB", "L2Cache", "MemoryAccess"])]
        aic_metrics: Option<String>,
        /// Whether to analyse the data after collection.
        #[clap(long, action)]
        analyse: bool,
        /// Whether to enable async mode.
        #[clap(long, action)]
        async_mode: bool,
        /// Whether to collect L2 cache.
        #[clap(long, action)]
        l2_cache: bool,
        /// Whether to collect op attributes.
        #[clap(long, action)]
        op_attr: bool,
        /// Whether to enable MSTX.
        #[clap(long, action)]
        msprof_tx: bool,
        /// GC detect threshold.
        #[clap(long)]
        gc_detect_threshold: Option<f32>,
        /// Whether to streamline data after analyse is complete.
        #[clap(long, value_parser = ["true", "false"], default_value = "true")]
        data_simplification: String,
        /// Types of data exported by the profiler.
        #[clap(long, value_parser = ["Text", "Db"], default_value = "Text")]
        export_type: String,
        /// Obtain the system data on the host side.
        #[clap(long, value_parser = parse_host_sys, default_value = "None")]
        host_sys: String,
        /// Whether to enable sys io.
        #[clap(long, action)]
        sys_io: bool,
        /// Whether to enable sys interconnection.
        #[clap(long, action)]
        sys_interconnection: bool,
        /// The domain that needs to be enabled in mstx mode.
        #[clap(long, value_parser = validate_config_value)]
        mstx_domain_include: Option<String>,
        /// Domains that do not need to be enabled in mstx mode.
        #[clap(long, value_parser = validate_config_value)]
        mstx_domain_exclude: Option<String>,
        /// Rank list to collect data.
        #[clap(long)]
        rank_list: Option<String>,
    },
    /// Ascend MSPTI Monitor
    NpuMonitor {
        /// Start NPU monitor.
        #[clap(long, action)]
        npu_monitor_start: bool,
        /// Stop NPU monitor.
        #[clap(long, action)]
        npu_monitor_stop: bool,
        /// NPU monitor report interval in seconds.
        #[clap(long, default_value_t = 60)]
        report_interval_s: u32,
        /// NPU monitor collect duration in seconds.
        #[clap(long, value_parser = parse_duration, default_value_t = 0.0)]
        duration: f32,
        /// MSPTI collect activity kind
        #[clap(long, value_parser = parse_mspti_activity_kinds, default_value = "Marker")]
        mspti_activity_kind: String,
        /// Log file for NPU monitor.
        #[clap(long, default_value = "")]
        log_file: String,
        /// Export type for NPU monitor.
        #[clap(long, value_parser = ["DB", "Jsonl"], default_value = "DB")]
        export_type: String,
        /// Jsonl rotate log lines for NPU monitor.
        #[clap(long, value_parser = parse_json_rotate_log_lines, default_value = "")]
        json_rotate_log_lines: String,
        /// Jsonl rotate log files for NPU monitor.
        #[clap(long, value_parser = parse_json_rotate_log_files, default_value = "", allow_negative_numbers = true)]
        json_rotate_log_files: String,
        /// Filter for NPU monitor.
        #[clap(long, value_parser = validate_config_value, default_value = "")]
        filter: String,
    }
}

struct ClientConfigPath {
    cert_path: PathBuf,
    key_path: PathBuf,
    ca_cert_path: PathBuf,
}

fn verify_certificate(cert_der: &[u8], is_root_cert: bool) -> Result<()> {
    // 解析 X509 证书
    let (_, cert) = X509Certificate::from_der(cert_der)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, format!("Failed to parse cert: {:?}", e)))?;

    // 检查证书版本是否为 X.509v3
    if cert.tbs_certificate.version != X509Version(2) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Certificate is not X.509v3"
        ).into());
    }

    // 检查证书签名算法
    let sig_alg = cert.signature_algorithm.algorithm;

    // 定义不安全的算法 OID
    let md2_rsa = oid!(1.2.840.113549.1.1.2);  // MD2 with RSA
    let md5_rsa = oid!(1.2.840.113549.1.1.4);  // MD5 with RSA
    let sha1_rsa = oid!(1.2.840.113549.1.1.5); // SHA1 with RSA

    // 检查是否使用不安全的算法
    if sig_alg == md2_rsa || sig_alg == md5_rsa || sig_alg == sha1_rsa {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Certificate uses insecure signature algorithm"
        ).into());
    }

    // 定义 RSA 签名算法 OID
    let rsa_sha256 = oid!(1.2.840.113549.1.1.11); // RSA with SHA256
    let rsa_sha384 = oid!(1.2.840.113549.1.1.12); // RSA with SHA384
    let rsa_sha512 = oid!(1.2.840.113549.1.1.13); // RSA with SHA512

    // 检查 RSA 密钥长度
    if sig_alg == rsa_sha256 || sig_alg == rsa_sha384 || sig_alg == rsa_sha512 {
        // 获取公钥
        if let Ok((_, public_key)) = SubjectPublicKeyInfo::from_der(&cert.tbs_certificate.subject_pki.subject_public_key.data) {
            if let Ok((_, rsa_key)) = RSAPublicKey::from_der(&public_key.subject_public_key.data) {
                // 检查 RSA 密钥长度
                let modulus = BigUint::from_bytes_be(&rsa_key.modulus);
                let key_length = modulus.bits();
                if key_length < MIN_RSA_KEY_LENGTH {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        format!("RSA key length {} bits is less than required {} bits", key_length, MIN_RSA_KEY_LENGTH)
                    ).into());
                }
            }
        }
    }

    // 检查证书的扩展域
    let mut has_ca_constraint = false;
    let mut has_key_usage = false;
    let mut has_crl_sign = false;
    let mut has_cert_sign = false;
    let mut has_extended_key_usage = false;
    let mut has_client_auth = false;

    for ext in cert.tbs_certificate.extensions() {
        if ext.oid == oid_registry::OID_X509_EXT_BASIC_CONSTRAINTS {
            if let Ok((_, constraints)) = BasicConstraints::from_der(ext.value) {
                has_ca_constraint = constraints.ca;
            } else {
                println!("Failed to parse Basic Constraints");
            }
        } else if ext.oid == oid_registry::OID_X509_EXT_KEY_USAGE {
            println!("Found Key Usage extension");
            if let Ok((_, usage)) = KeyUsage::from_der(ext.value) {
                has_key_usage = true;
                has_cert_sign = usage.key_cert_sign();
                has_crl_sign = usage.crl_sign();
            } else {
                println!("Failed to parse Key Usage");
            }
        } else if ext.oid == oid_registry::OID_X509_EXT_EXTENDED_KEY_USAGE {
            println!("Found Extended Key Usage extension");
            if let Ok((_, usage)) = ExtendedKeyUsage::from_der(ext.value) {
                has_extended_key_usage = true;
                has_client_auth = usage.client_auth;
            } else {
                println!("Failed to parse Extended Key Usage");
            }
        }
    }

    // 根据证书类型进行不同的验证
    if is_root_cert {
        // 根证书验证要求
        if !has_ca_constraint {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Root certificate must have CA constraint"
            ).into());
        }
        if !has_key_usage {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Root certificate must have key usage extension"
            ).into());
        }
        if !has_cert_sign {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Root certificate must have certificate signature permission"
            ).into());
        }
        if !has_crl_sign {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Root certificate must have CRL signature permission"
            ).into());
        }
    } else {
        // 客户端证书验证要求
        if has_ca_constraint {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Client certificate should not have CA constraint"
            ).into());
        }
        if !has_key_usage {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Client certificate must have key usage extension"
            ).into());
        }
        if !has_extended_key_usage {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Client certificate must have extended key usage extension"
            ).into());
        }
        if !has_client_auth {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Client certificate must have clientAuth extended key usage"
            ).into());
        }
    }

    // 检查证书有效期
    let now = chrono::Utc::now();
    let not_before = chrono::DateTime::from_timestamp(
        cert.tbs_certificate.validity.not_before.timestamp(),
        0
    ).ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Invalid not_before date"))?;

    let not_after = chrono::DateTime::from_timestamp(
        cert.tbs_certificate.validity.not_after.timestamp(),
        0
    ).ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Invalid not_after date"))?;

    if now < not_before {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("Certificate is not yet valid. Valid from: {}", not_before)
        ).into());
    }

    if now > not_after {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("Certificate has expired. Expired at: {}", not_after)
        ).into());
    }

    Ok(())
}

fn is_cert_revoked(cert_der: &[u8], crl_path: &PathBuf) -> Result<bool> {
    // 解析 X509 证书
    let (_, cert) = X509Certificate::from_der(cert_der)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, format!("Failed to parse cert: {:?}", e)))?;

    // 读取 CRL 文件
    let crl_data = read_to_string(crl_path)?;
    let (_, pem) = pem::parse_x509_pem(crl_data.as_bytes())
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, format!("Failed to parse CRL PEM: {:?}", e)))?;

    // 解析 CRL
    let (_, crl) = CertificateRevocationList::from_der(&pem.contents)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, format!("Failed to parse CRL: {:?}", e)))?;

    // 检查 CRL 的有效期
    let now = chrono::Utc::now();
    let crl_not_before = chrono::DateTime::from_timestamp(
        crl.tbs_cert_list.this_update.timestamp(),
        0
    ).ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Invalid CRL this_update date"))?;

    let crl_not_after = if let Some(next_update) = crl.tbs_cert_list.next_update {
        chrono::DateTime::from_timestamp(
            next_update.timestamp(),
            0
        ).ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Invalid CRL next_update date"))?
    } else {
        crl_not_before + chrono::Duration::days(365)
    };

    // 检查 CRL 是否在有效期内
    if now < crl_not_before {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("CRL is not yet valid. Valid from: {}", crl_not_before)
        ).into());
    }

    if now > crl_not_after {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("CRL has expired. Expired at: {}", crl_not_after)
        ).into());
    }

    // 获取证书序列号
    let cert_serial = cert.tbs_certificate.serial.to_bigint()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Failed to convert certificate serial to BigInt"))?;

    // 检查 CRL 吊销条目
    for revoked in crl.iter_revoked_certificates() {
        let revoked_serial = revoked.user_certificate.to_bigint()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "Failed to convert revoked certificate serial to BigInt"))?;

        if revoked_serial == cert_serial {
            return Ok(true);
        }
    }
    Ok(false)
}

enum DynoClient {
    Secure(StreamOwned<ClientConnection, TcpStream>),
    Insecure(TcpStream),
}

fn create_dyno_client(
    host: &str,
    port: u16,
    certs_dir: &str,
) -> Result<DynoClient> {
    if certs_dir == NO_CERTS_MODE {
        println!("Running in no-certificate mode");
        create_dyno_client_with_no_certs(host, port)
    } else {
        println!("Running in certificate mode");
        let certs_dir = PathBuf::from(certs_dir);
        let config = ClientConfigPath {
            cert_path: certs_dir.join("client.crt"),
            key_path: certs_dir.join("client.key"),
            ca_cert_path: certs_dir.join("ca.crt"),
        };
        let client = create_dyno_client_with_certs(host, port, &config)?;
        Ok(DynoClient::Secure(client))
    }
}

fn create_dyno_client_with_no_certs(
    host: &str,
    port: u16,
) -> Result<DynoClient> {
    let addr = (host, port)
        .to_socket_addrs()?
        .next()
        .ok_or_else(|| err(format!("failed to resolve {}:{}", host, port)))?;
    let stream = TcpStream::connect(addr)?;
    Ok(DynoClient::Insecure(stream))
}

// 安全清除密码的函数
fn secure_clear_password(password: &mut Vec<u8>) {
    if !password.is_empty() {
        // 使用零覆盖密码数据
        for byte in password.iter_mut() {
            *byte = 0;
        }
        // 清空向量
        password.clear();
        // 收缩向量容量，释放内存
        password.shrink_to_fit();
    }
}

fn create_dyno_client_with_certs(
    host: &str,
    port: u16,
    config: &ClientConfigPath,
) -> Result<StreamOwned<ClientConnection, TcpStream>> {
    println!("Loading CA cert from: {}", config.ca_cert_path.display());
    let mut root_store = RootCertStore::empty();
    let ca_file = File::open(&config.ca_cert_path)?;
    let mut ca_reader = BufReader::new(ca_file);
    let ca_certs = rustls_pemfile::certs(&mut ca_reader)?;
    for ca_cert in &ca_certs {
        verify_certificate(ca_cert, true)?;  // 验证根证书
    }
    for ca_cert in ca_certs {
        root_store.add(&Certificate(ca_cert))?;
    }

    println!("Loading client cert from: {}", config.cert_path.display());
    let cert_file = File::open(&config.cert_path)?;
    let mut cert_reader = BufReader::new(cert_file);
    let certs = rustls_pemfile::certs(&mut cert_reader)?;

    // 检查客户端证书的基本要求
    for cert in &certs {
        verify_certificate(cert, false)?;  // 验证客户端证书
    }

    // 检查证书吊销状态，CRL 为必需文件
    let crl_path = config.cert_path.parent().unwrap().join("ca.crl");
    if !crl_path.exists() {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("CRL file does not exist: {}", crl_path.display())
        ).into());
    }
    println!("Checking CRL file: {}", crl_path.display());
    for cert in &certs {
        match is_cert_revoked(cert, &crl_path) {
            Ok(true) => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "Certificate is revoked"
                ).into());
            }
            Ok(false) => {}
            Err(e) => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("CRL verification failed: {}", e)
                ).into());
            }
        }
    }

    let certs = certs.into_iter().map(Certificate).collect();

    println!("Loading client key from: {}", config.key_path.display());
    let key_file = File::open(&config.key_path)?;
    let mut key_reader = BufReader::new(key_file);

    // 检查私钥是否加密
    let mut key_data = Vec::new();
    key_reader.read_to_end(&mut key_data)?;
    let key_str = String::from_utf8_lossy(&key_data);
    let is_encrypted = key_str.contains("ENCRYPTED");

    // 根据是否加密来加载私钥
    let keys = if is_encrypted {
        // 如果私钥是加密的，请求用户输入密码
        let mut password = prompt_password("Please enter the certificate password: ")?.into_bytes();
        let pkey = PKey::private_key_from_pem_passphrase(&key_data, &password)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, format!("Failed to decrypt private key: {}", e)))?;

        // 手动清除密码
        secure_clear_password(&mut password);

        // 返回私钥
        vec![pkey.private_key_to_der()
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, format!("Failed to convert private key to DER: {}", e)))?]
    } else {
        // 如果私钥未加密，直接加载
        let mut key_reader = BufReader::new(File::open(&config.key_path)?);
        rustls_pemfile::pkcs8_private_keys(&mut key_reader)?
    };

    if keys.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "No private key found in the key file"
        ).into());
    }
    let key = PrivateKey(keys[0].clone());

    let config = rustls::ClientConfig::builder()
        .with_safe_defaults()
        .with_root_certificates(root_store)
        .with_client_auth_cert(certs, key)?;

    let server_name = rustls::ServerName::try_from(host)
        .map_err(|e| io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("Invalid hostname: {}", e)
        ))?;

    let conn = rustls::ClientConnection::new(
        Arc::new(config),
        server_name
    )?;

    // Validate all local material (CA, client cert, CRL, key) before connecting.
    let addr = (host, port)
        .to_socket_addrs()?
        .next()
        .ok_or_else(|| io::Error::new(
            io::ErrorKind::NotFound,
            "Could not resolve the host address"
        ))?;
    let stream = TcpStream::connect(addr)?;

    Ok(StreamOwned::new(conn, stream))
}


fn main() {
    if let Err(error) = run() {
        eprintln!("error: {}", error);
        std::process::exit(1);
    }
}

fn run() -> Result<()> {
    if utils::is_root() {
        println!(
            "Security Warning: Do not run this tool as root. \
            Running with elevated privileges may compromise system security. \
            Use a regular user account."
        );
    }
    let Opts {
        hostname,
        port,
        certs_dir,
        cmd,
    } = Opts::parse();

    if certs_dir != NO_CERTS_MODE && !PathUtils::check_dir(&certs_dir, true, true) {
        return Err(err("--certs_dir must be a valid directory!"));
    }
    let client = create_dyno_client(&hostname, port, &certs_dir)
        .map_err(|e| err(format!("failed to set up connection to {}:{}: {}", hostname, port, e)))?;

    match cmd {
        Command::Status => status::run_status(client),
        Command::Version => version::run_version(client),
        Command::Nputrace {
            job_id,
            pids,
            log_file,
            iterations,
            start_step,
            process_limit,
            record_shapes,
            profile_memory,
            with_stack,
            with_flops,
            with_modules,
            activities,
            analyse,
            async_mode,
            profiler_level,
            aic_metrics,
            l2_cache,
            op_attr,
            msprof_tx,
            gc_detect_threshold,
            data_simplification,
            export_type,
            host_sys,
            sys_io,
            sys_interconnection,
            mstx_domain_include,
            mstx_domain_exclude,
            rank_list,
        } => {
            if let Some(value) = &rank_list {
                if let Err(err_msg) = parse_comma_separated_integers(value) {
                    return Err(err(format!("invalid value for '--rank-list': {}", err_msg)));
                }
            }
            if rank_list.is_some() && analyse && !async_mode {
                println!(
                    "WARNING: --analyse is ignored when --rank-list is used without --async-mode; \
                    ranks in the list will be collected without parsing. Add --async-mode to enable parsing."
                );
            }
            if !PathUtils::check_dir(&log_file, false, false) {
                return Err(err("--log-file must be a valid directory!"));
            }
            let trigger_config = NpuTraceTriggerConfig::IterationBased {
                start_step,
                iterations,
            };

            let aic_metrics = resolve_aic_metrics(&profiler_level, aic_metrics);

            let trace_options = NpuTraceOptions {
                record_shapes,
                profile_memory,
                with_stack,
                with_flops,
                with_modules,
                activities,
                analyse,
                async_mode,
                profiler_level,
                aic_metrics,
                l2_cache,
                op_attr,
                msprof_tx,
                gc_detect_threshold,
                data_simplification,
                export_type,
                host_sys,
                sys_io,
                sys_interconnection,
                mstx_domain_include,
                mstx_domain_exclude,
                rank_list,
            };
            let trace_config = NpuTraceConfig {
                log_file,
                trigger_config,
                trace_options,
            };
            nputrace::run_nputrace(client, job_id, &pids, process_limit, trace_config)
        }
        Command::NpuMonitor {
            npu_monitor_start,
            npu_monitor_stop,
            report_interval_s,
            duration,
            mspti_activity_kind,
            log_file,
            export_type,
            json_rotate_log_lines,
            json_rotate_log_files,
            filter,
        } => {
            if !log_file.is_empty() && !PathUtils::check_dir(&log_file, false, false) {
                return Err(err("--log-file must be a valid directory!"));
            }
            let npu_mon_config = NpuMonitorConfig {
                npu_monitor_start,
                npu_monitor_stop,
                report_interval_s,
                duration,
                mspti_activity_kind,
                log_file,
                export_type,
                json_rotate_log_lines,
                json_rotate_log_files,
                filter,
            };
            npumonitor::run_npumonitor(client, npu_mon_config)
        }
        // ... add new commands here
    }
}

#[cfg(test)]
mod test {
    use super::*;

    #[test]
    fn test_validate_config_value_accepts_normal_values() {
        assert_eq!(validate_config_value("domain1,domain2").unwrap(), "domain1,domain2");
        assert_eq!(validate_config_value("Kernel:add;API:launch").unwrap(), "Kernel:add;API:launch");
        assert!(validate_config_value("").is_ok());
    }

    #[test]
    fn test_validate_config_value_rejects_config_injection() {
        // A real newline would add a second `key=value` entry.
        assert!(validate_config_value("x\nPROFILE_IS_RANK=false").is_err());
        // A literal `\n` is the transport separator used by the config string.
        assert!(validate_config_value("x\\nPROFILE_IS_RANK=false").is_err());
        // A trailing backslash would escape the separator.
        assert!(validate_config_value("x\\").is_err());
        assert!(validate_config_value("x\rY").is_err());
        assert!(validate_config_value("x\tY").is_err());
    }

    #[test]
    fn test_parse_comma_separated_integers_reports_invalid_value() {
        assert_eq!(
            parse_comma_separated_integers("1,2,x").unwrap_err(),
            "invalid integer value 'x'"
        );
        assert_eq!(
            parse_comma_separated_integers("1,,2").unwrap_err(),
            "must be a comma-separated list of integers"
        );
    }

    #[test]
    fn test_option_validators_report_supported_values() {
        let mspti = parse_mspti_activity_kinds("bad").unwrap_err();
        assert!(mspti.contains("unsupported activity kind 'bad'"));
        assert!(!mspti.contains(".]"));

        let host = parse_host_sys("bad").unwrap_err();
        assert!(host.contains("unsupported host system 'bad'"));
        assert!(!host.contains(".]"));

        assert_eq!(parse_duration("-1").unwrap_err(), "Must be a non-negative number");
    }

    #[test]
    fn test_default_aic_metrics_follows_profiler_level() {
        assert_eq!(default_aic_metrics("Level1"), "PipeUtilization");
        assert_eq!(default_aic_metrics("Level2"), "PipeUtilization");
        assert_eq!(default_aic_metrics("Level0"), "AiCoreNone");
        assert_eq!(default_aic_metrics("Level_none"), "AiCoreNone");
    }

    #[test]
    fn test_explicit_aic_metrics_overrides_profiler_level_default() {
        assert_eq!(
            resolve_aic_metrics("Level1", Some("AiCoreNone".to_string())),
            "AiCoreNone"
        );
        assert_eq!(
            resolve_aic_metrics("Level0", Some("Memory".to_string())),
            "Memory"
        );
    }
}
