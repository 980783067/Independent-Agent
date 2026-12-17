import { execFileSync } from 'node:child_process';
import { realpathSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { basename } from 'node:path';

const receiptLimit = 20;

function summarize({ files, bytes, oldBytes, truncated, errors }) {
  return { files, bytes, older_than_30_days_bytes: oldBytes, truncated, errors: errors.length };
}

export function cleanup(plan, cleaner) {
  if (plan.kind === 'cleanup-restore') {
    return { quarantine_id: plan.quarantine_id, ...cleaner.restore(plan.quarantine_id) };
  }
  if (plan.kind === 'cleanup-maintenance') {
    const report = cleaner.maintenance.apply(plan.snapshot);
    return {
      quarantined: report.moved.map(({ id, type, category, original, files, bytes }) => ({
        quarantine_id: id, type, category, name: basename(original), files, bytes,
      })),
      skipped: report.skipped,
      recoverable: true,
    };
  }
  if (plan.kind !== 'cleanup-scan' && plan.kind !== 'cleanup-quarantine') {
    throw new Error('未知清理任务');
  }

  const report = cleaner.scan();
  if (plan.kind === 'cleanup-quarantine') {
    if (report.errors.length || report.truncated) {
      throw new Error('下载目录扫描未完成，无法核实隔离候选');
    }
    const candidate = report.rows.find(row =>
      row.eligible && row.name === plan.candidate && row.sha256 === plan.sha256
    );
    if (!candidate) {
      throw new Error('候选文件已变化或不在允许的范围内，请重新扫描');
    }
    const record = cleaner.quarantine(candidate.id);
    return {
      quarantine_id: record.id, candidate: candidate.name,
      bytes: record.bytes, sha256: record.sha256, recoverable: true,
    };
  }

  const eligible = report.rows.filter(row => row.eligible && row.name.length <= 120);
  const recoverable = cleaner.receipts().sort((first, second) => second.time.localeCompare(first.time));
  const maintenance = cleaner.maintenance.scan();
  return {
    disk: { total_bytes: report.disk.total, available_bytes: report.disk.available },
    downloads: {
      files_reviewed: report.rows.length,
      eligible_count: eligible.length,
      eligible_bytes: eligible.reduce((total, row) => total + row.bytes, 0),
      duplicate_groups: report.duplicates.length, skipped_hashes: report.skippedHashes,
      scan_truncated: report.truncated,
      errors: report.errors.map(issue => issue.error),
      candidates: eligible.slice(0, receiptLimit).map(({ name, bytes, sha256 }) => ({ candidate: name, bytes, sha256 })),
    },
    caches: summarize(report.cache),
    temporary: summarize(report.temp),
    maintenance: {
      snapshot: maintenance.snapshot,
      eligible_count: maintenance.eligible.length,
      directories: maintenance.rows.slice(0, receiptLimit).map(({ type, category, root, status, files, bytes }) => ({
        type, category, name: basename(root), status, files, bytes,
      })),
      omitted_directories: Math.max(0, maintenance.rows.length - receiptLimit),
    },
    recoverable_count: recoverable.length,
    recoverable: recoverable.slice(0, receiptLimit).map(({ id, name, category, bytes, time }) => ({
      quarantine_id: id, candidate: name, category, bytes, time,
    })),
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const modulePath = join(homedir(), 'Documents', 'PC-02 AI Workspace', 'SmartCleaner-V1.1', 'cleaner.mjs');
    const { createCleaner } = await import(pathToFileURL(modulePath).href);
    const temp = realpathSync(execFileSync('/usr/bin/getconf', ['DARWIN_USER_TEMP_DIR'], { encoding: 'utf8' }).trim());
    process.stdout.write(JSON.stringify(cleanup(JSON.parse(process.argv[2]), createCleaner({ temp }))));
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
