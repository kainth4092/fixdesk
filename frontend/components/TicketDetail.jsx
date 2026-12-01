"use client";

import React, { useState, useEffect } from "react";
import { X, Copy, Check, ExternalLink, ShieldAlert, FileCode2, MessageSquare, GitBranch, GitPullRequest, Play, Lock, RefreshCw, Eye, CheckCircle2, AlertTriangle } from "lucide-react";
import Stamp from "./Stamp";
import SqlBlock from "./SqlBlock";
import DataTable from "./DataTable";
import { getChannelInfo } from "./Strip";
import { formatClockTime } from "../lib/formatters";

const PIPELINE_STEPS = [
  { key: "classify", label: "01 Classify" },
  { key: "investigate", label: "02 Investigate" },
  { key: "propose_fix", label: "03 Propose Fix" },
  { key: "test_fix", label: "04 Sandbox Test" },
  { key: "await_approval", label: "05 Human Gate" },
  { key: "apply_fix", label: "06 Apply" },
  { key: "notify", label: "07 Notify" },
];

function getSafeExternalUrl(raw) {
  if (!raw || typeof raw !== "string") return null;
  try {
    const parsed = new URL(raw);
    if (["http:", "https:", "mailto:"].includes(parsed.protocol)) {
      return parsed.toString();
    }
  } catch {
    return null;
  }
  return null;
}

function DiffViewer({ diffText }) {
  if (!diffText) return null;
  const lines = diffText.split("\n");
  return (
    <div className="border border-grid rounded-xs overflow-hidden bg-raised font-mono text-xs">
      <div className="px-3 py-1.5 border-b border-grid bg-sunken font-bold text-[10.5px] uppercase tracking-wider text-muted">
        Unified Diff Proposal
      </div>
      <pre className="p-3 overflow-x-auto leading-relaxed m-0 text-[11.5px]">
        {lines.map((line, i) => {
          const isAdd = line.startsWith("+") && !line.startsWith("+++");
          const isDel = line.startsWith("-") && !line.startsWith("---");
          const isHunk = line.startsWith("@@");
          return (
            <div
              key={i}
              className={`px-1.5 rounded-xs ${
                isAdd
                  ? "bg-sage-tint text-sage-ink font-semibold"
                  : isDel
                  ? "bg-seal-tint text-seal-ink font-semibold"
                  : isHunk
                  ? "text-route-data-ink font-bold"
                  : "text-ink"
              }`}
            >
              {line || " "}
            </div>
          );
        })}
      </pre>
    </div>
  );
}

export default function TicketDetail({
  ticket,
  isOpen = false,
  isLoading = false,
  onClose = () => {},
  onApprove = () => {},
  onReject = () => {},
  onRunCodingAgent = null,
  onVerifyTicket = null,
  onSyncPr = null,
  authState = { authenticated: false, username: null },
  onOpenLogin = () => {},
  isApproving = false,
  isRejecting = false,
  isRunningCodingAgent = false,
  isVerifying = false,
  isSyncingPr = false,
  codingAgentError = null,
  verificationError = null,
  stampAnimate = false,
}) {
  const [confirmingApprove, setConfirmingApprove] = useState(false);
  const [showRejectInput, setShowRejectInput] = useState(false);
  const [rejectReason, setRejectReason] = useState("");
  const [copiedFix, setCopiedFix] = useState(false);
  const [selectedViewport, setSelectedViewport] = useState("all");
  const [imgErrors, setImgErrors] = useState({});
  const onCloseRef = React.useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e) => {
      if (e.key === "Escape") onCloseRef.current();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isOpen]);

  if (!isOpen) return null;

  const isFlagged = Boolean(ticket?.is_flagged || ticket?.status === "flagged");
  const isVerificationFailed = ticket?.status === "verification_failed";
  const isPendingApproval = ticket?.status === "fix_ready" && !isFlagged && !isVerificationFailed;
  const isApprovedAwaitingMerge = ticket?.status === "approved";
  const isMerged = ticket?.status === "merged";
  const isClosed = ticket?.status === "closed";
  const isApplied = ticket?.status === "done";
  const isRejected = ticket?.status === "rejected";

  const authRole = String(authState?.role || "").toLowerCase();
  const canReview = !authState?.authenticated || authRole === "reviewer" || authRole === "admin";
  const isViewerOnly = Boolean(authState?.authenticated && authRole === "viewer");
  const deployStatus = ticket?.deploy_status || {};
  const isStagingProposal =
    ticket?.classification === "deploy_request" ||
    ticket?.proposed_fix?.fix_type === "staging_deploy";

  const clientName =
    ticket?.client_name || ticket?.sender_name || ticket?.sender || "Client";
  const clientEmail =
    ticket?.client_email || ticket?.sender_email || "—";
  const messageContent =
    ticket?.message || ticket?.original_message || ticket?.issue || "";

  const chInfo = getChannelInfo(ticket?.channel);
  const ChannelIcon = chInfo.Icon;

  const investigationText =
    typeof ticket?.investigation === "string"
      ? ticket.investigation
      : ticket?.investigation?.root_cause ||
        ticket?.investigation?.recommendation ||
        ticket?.root_cause ||
        "Investigation pending or completed without summary.";

  const proposedFix = ticket?.proposed_fix || {};
  const unifiedDiff =
    typeof proposedFix === "object" ? proposedFix.unified_diff : null;
  const sqlPatch =
    typeof proposedFix === "object" ? proposedFix.sql_patch : null;
  const fallbackPatchText =
    typeof proposedFix === "string"
      ? proposedFix
      : proposedFix.patch || proposedFix.code || proposedFix.answer_draft || "";

  const copyPayload = unifiedDiff || sqlPatch || fallbackPatchText;

  const sandboxDiff = ticket?.sandbox_diff || {};
  const beforeCounts = sandboxDiff.before_counts || null;
  const afterCounts = sandboxDiff.after_counts || null;
  const sandboxRows = [];
  if (beforeCounts || afterCounts) {
    const keys = Array.from(
      new Set([
        ...Object.keys(beforeCounts || {}),
        ...Object.keys(afterCounts || {}),
      ])
    );
    keys.forEach((k) => {
      sandboxRows.push({
        metric: k.replace(/_/g, " "),
        before: beforeCounts?.[k] ?? "—",
        after: afterCounts?.[k] ?? "—",
      });
    });
    if (typeof sandboxDiff.rows_affected === "number") {
      sandboxRows.push({
        metric: "rows affected",
        before: 0,
        after: sandboxDiff.rows_affected,
      });
    }
  }

  const handleCopyFix = () => {
    if (!copyPayload) return;
    navigator.clipboard.writeText(copyPayload);
    setCopiedFix(true);
    setTimeout(() => setCopiedFix(false), 1800);
  };

  const stampVariant = isFlagged
    ? "flagged"
    : isMerged
    ? "merged"
    : isApprovedAwaitingMerge
    ? "approved"
    : isApplied
    ? "applied"
    : isVerificationFailed
    ? "verification_failed"
    : isClosed
    ? "closed"
    : isRejected
    ? "rejected"
    : isPendingApproval
    ? "needs_review"
    : ticket?.status === "needs_triage"
    ? "needs_triage"
    : ticket?.status === "queued"
    ? "queued"
    : ticket?.status === "investigating"
    ? "investigating"
    : "new";

  const linkedCode = Array.isArray(ticket?.linked_code) ? ticket.linked_code : [];
  const followups = Array.isArray(ticket?.thread_followups) ? ticket.thread_followups : [];
  const attachments = Array.isArray(ticket?.attachments) ? ticket.attachments : [];
  const codingAgentRun =
    ticket?.coding_agent_run && typeof ticket.coding_agent_run === "object"
      ? ticket.coding_agent_run
      : null;
  const verificationReport =
    ticket?.verification_report &&
    typeof ticket.verification_report === "object" &&
    Object.keys(ticket.verification_report).length > 0
      ? ticket.verification_report
      : codingAgentRun?.verification && typeof codingAgentRun.verification === "object"
      ? codingAgentRun.verification
      : null;
  const verificationScreenshots = Array.isArray(verificationReport?.screenshots)
    ? verificationReport.screenshots.filter(
        (s) => selectedViewport === "all" || String(s.viewport) === String(selectedViewport)
      )
    : [];
  const apiChecks = Array.isArray(verificationReport?.api_checks) ? verificationReport.api_checks : [];
  const axeViolations = Array.isArray(verificationReport?.axe_violations) ? verificationReport.axe_violations : [];
  const consoleErrors = Array.isArray(verificationReport?.console_errors) ? verificationReport.console_errors : [];
  const failedRequests = Array.isArray(verificationReport?.failed_requests) ? verificationReport.failed_requests : [];
  const hasCodingRun = Boolean(
    codingAgentRun &&
      (codingAgentRun.status || codingAgentRun.branch_name || codingAgentRun.stop_reason || codingAgentRun.pr_url)
  );
  const canRunCodingAgent =
    !isFlagged &&
    ["frontend_bug", "backend_bug", "api_issue", "code_bug"].includes(ticket?.classification);

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-ink/45"
      role="dialog"
      aria-modal="true"
      aria-label={ticket ? `Ticket ${ticket.id} inspection sheet` : "Ticket sheet"}
      onClick={onClose}
    >
      <div
        className="relative w-full max-w-2xl h-full bg-paper border-s border-grid flex flex-col overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Sheet Header */}
        <header className="px-5 py-3.5 border-b border-grid bg-raised flex items-center justify-between gap-3 shrink-0">
          <div className="flex items-center gap-2.5 min-w-0 flex-wrap">
            <span className="font-mono text-sm font-bold text-ink tabular-mono">
              #{ticket?.id || "..."}
            </span>
            {ticket?.classification && (
              <span className="px-2 py-0.5 rounded-xs border border-grid bg-sunken font-mono text-[10.5px] font-bold uppercase text-ink">
                {String(ticket.classification).replace(/_/g, " ")}
              </span>
            )}
            <span className="font-mono text-[11px] text-muted tabular-mono">
              Confidence:{" "}
              {ticket?.confidence ? `${Math.round(ticket.confidence * 100)}%` : "—"}
            </span>
          </div>

          <div className="flex items-center gap-2.5 shrink-0">
            <Stamp
              variant={stampVariant}
              shape="square"
              size="md"
              animate={stampAnimate}
            />
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 rounded-xs border border-grid bg-raised text-ink hover:border-ink cursor-pointer"
              aria-label="Close ticket sheet"
            >
              <X className="w-4 h-4" strokeWidth={1.6} />
            </button>
          </div>
        </header>

        {/* Sheet Body */}
        {isLoading || !ticket ? (
          <div className="p-6 space-y-3 font-mono text-xs text-muted">
            Loading ticket record and sandbox evidence...
          </div>
        ) : (
          <div className="flex-1 overflow-y-auto p-5 space-y-5">
            {/* Title */}
            <div>
              <h2 className="font-serif text-xl font-semibold text-ink leading-snug break-words">
                {ticket.title || ticket.issue || messageContent || "Support Ticket"}
              </h2>
            </div>

            {/* 1. Original Message (strictly escaped text node, never HTML) */}
            <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-grid font-mono text-[11px]">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="font-bold text-ink truncate">{clientName}</span>
                  <span className="text-muted truncate">&lt;{clientEmail}&gt;</span>
                </div>
                <div className="flex items-center gap-2">
                  {ticket.target_project && (
                    <span className="px-1.5 py-0.5 rounded-xs border border-grid bg-paper text-muted font-semibold">
                      {ticket.target_project}
                    </span>
                  )}
                  <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-xs border border-grid bg-sunken text-ink font-bold">
                    <ChannelIcon className="w-3 h-3" strokeWidth={1.6} />
                    {chInfo.label}
                  </span>
                  {getSafeExternalUrl(ticket.thread_url) && (
                    <a
                      href={getSafeExternalUrl(ticket.thread_url)}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-route-data-ink underline font-semibold"
                    >
                      <span>Thread</span>
                      <ExternalLink className="w-3 h-3" strokeWidth={1.6} />
                    </a>
                  )}
                </div>
              </div>

              <div className="font-sans text-sm text-ink leading-relaxed whitespace-pre-wrap break-words bg-sunken/50 p-3 rounded-xs border border-grid/70">
                {messageContent}
              </div>

              {attachments.length > 0 && (
                <div className="flex flex-wrap gap-1.5 pt-1 font-mono text-[10.5px] text-muted">
                  {attachments.map((att, idx) => (
                    <span key={idx} className="px-1.5 py-0.5 rounded-xs border border-grid bg-paper text-ink">
                      {att.name || att.kind || "attachment"}
                    </span>
                  ))}
                </div>
              )}
            </section>

            {/* Routing & Linked Code Context (Phase 1 Code RAG) */}
            {(ticket.routed_agent || ticket.classification_reason || ticket.suspected_area || linkedCode.length > 0) && (
              <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-grid">
                  <div className="flex items-center gap-1.5 font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                    <FileCode2 className="w-3.5 h-3.5 text-route-data-ink" strokeWidth={1.6} />
                    <span>Specialist Routing &amp; Code Context</span>
                  </div>
                  {ticket.routed_agent && (
                    <span className="px-2 py-0.5 rounded-xs border border-grid bg-sunken font-mono text-[10.5px] font-bold text-ink">
                      Agent: {String(ticket.routed_agent).replace(/_/g, " ")}
                    </span>
                  )}
                </div>

                {ticket.classification_reason && (
                  <p className="font-mono text-[11px] text-muted leading-snug break-words">
                    Classifier note: {ticket.classification_reason}
                  </p>
                )}

                {ticket.suspected_area && (
                  <p className="font-sans text-xs text-ink leading-relaxed break-words">
                    {ticket.suspected_area}
                  </p>
                )}

                {linkedCode.length > 0 ? (
                  <ul className="space-y-1.5">
                    {linkedCode.map((item, idx) => (
                      <li
                        key={`${item.file_path || idx}-${item.start_line || 0}`}
                        className="p-2 rounded-xs border border-grid bg-paper flex flex-col gap-0.5"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px]">
                          <span className="font-bold text-route-data-ink break-all">
                            {item.citation || `${item.file_path}:${item.start_line}-${item.end_line}`}
                          </span>
                          {item.symbol_name && (
                            <span className="px-1.5 py-0 rounded-xs border border-grid bg-sunken text-ink text-[10px]">
                              {item.symbol_name}
                            </span>
                          )}
                        </div>
                        {item.summary && (
                          <span className="font-sans text-[11.5px] text-muted leading-snug break-words">
                            {item.summary}
                          </span>
                        )}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="font-mono text-[11px] text-muted">
                    No relevant code chunks found in indexed codebase.
                  </div>
                )}
              </section>
            )}

            {/* Phase 3: Autonomous Coding Agent Trace & Pull Request */}
            {(hasCodingRun || canRunCodingAgent || codingAgentError) && (
              <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-grid">
                  <div className="flex items-center gap-1.5 font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                    <GitPullRequest className="w-3.5 h-3.5 text-sage-ink" strokeWidth={1.6} />
                    <span>Coding Agent (Branch &amp; PR)</span>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    {codingAgentRun?.status && (
                      <span
                        className={`px-2 py-0.5 rounded-xs border font-mono text-[10px] font-bold uppercase ${
                          codingAgentRun.status === "pr_ready"
                            ? "border-sage bg-sage-tint text-sage-ink"
                            : codingAgentRun.status === "budget_exceeded"
                            ? "border-amber bg-amber-tint text-amber-ink"
                            : "border-seal bg-seal-tint text-seal-ink"
                        }`}
                      >
                        {String(codingAgentRun.status).replace(/_/g, " ")}
                      </span>
                    )}
                    {canRunCodingAgent && onRunCodingAgent && !isViewerOnly && (
                      <button
                        type="button"
                        disabled={isRunningCodingAgent}
                        onClick={() => onRunCodingAgent(ticket.id, false)}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-xs border border-ink bg-ink text-paper font-mono text-[10px] font-bold uppercase tracking-wider hover:opacity-90 disabled:opacity-45 cursor-pointer"
                      >
                        <Play className="w-3 h-3" strokeWidth={1.8} />
                        <span>{isRunningCodingAgent ? "Running..." : hasCodingRun ? "Re-run Coding Agent" : "Run Coding Agent"}</span>
                      </button>
                    )}
                  </div>
                </div>

                {isRunningCodingAgent && (
                  <div className="p-2.5 rounded-xs border border-grid bg-paper font-mono text-xs text-muted">
                    Creating isolated worktree, running test-first reproduction, patching, and preparing PR...
                  </div>
                )}

                {(codingAgentError || codingAgentRun?.stop_reason) && (
                  <div
                    role="alert"
                    className={`p-2.5 rounded-xs border font-mono text-[11px] leading-snug break-words ${
                      codingAgentRun?.budget_stopped
                        ? "border-amber bg-amber-tint text-amber-ink"
                        : "border-seal bg-seal-tint text-seal-ink"
                    }`}
                  >
                    {codingAgentError || codingAgentRun.stop_reason}
                  </div>
                )}

                {!hasCodingRun && !isRunningCodingAgent && !codingAgentError && (
                  <p className="font-mono text-[11px] text-muted">
                    Not executed yet. Click Run Coding Agent (runs in an isolated fix/* worktree on the allowed repo only; never touches main).
                  </p>
                )}

                {hasCodingRun && (
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center gap-2 font-mono text-[11px]">
                      {codingAgentRun.branch_name && (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-xs border border-grid bg-paper text-ink">
                          <GitBranch className="w-3 h-3 text-route-data-ink" strokeWidth={1.6} />
                          {codingAgentRun.branch_name}
                        </span>
                      )}
                      {codingAgentRun.pr_label && (
                        <span className="px-2 py-0.5 rounded-xs border border-grid bg-sunken text-ink">
                          Label: {codingAgentRun.pr_label}
                        </span>
                      )}
                      <span className="px-2 py-0.5 rounded-xs border border-grid bg-paper text-muted tabular-mono">
                        Retries: {codingAgentRun.retries ?? 0}/2
                      </span>
                      {getSafeExternalUrl(codingAgentRun.pr_url) ? (
                        <a
                          href={getSafeExternalUrl(codingAgentRun.pr_url)}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-xs border border-sage bg-sage-tint text-sage-ink font-bold underline"
                        >
                          <span>PR #{codingAgentRun.pr_number || ""}</span>
                          <ExternalLink className="w-3 h-3" strokeWidth={1.6} />
                        </a>
                      ) : (
                        codingAgentRun.pr_url && (
                          <span className="px-2 py-0.5 rounded-xs border border-grid bg-sunken text-ink font-semibold">
                            {codingAgentRun.pr_url}
                          </span>
                        )
                      )}
                      {codingAgentRun.pr_number && onSyncPr && !isMerged && !isClosed && !isRejected && (
                        <button
                          type="button"
                          onClick={() => onSyncPr(ticket.id)}
                          disabled={isSyncingPr}
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-xs border border-grid bg-paper text-ink hover:border-ink font-mono text-[10px] font-semibold cursor-pointer disabled:opacity-50"
                        >
                          <RefreshCw className={`w-3 h-3 ${isSyncingPr ? "animate-spin" : ""}`} strokeWidth={1.6} />
                          <span>{isSyncingPr ? "Syncing..." : "Sync PR Status"}</span>
                        </button>
                      )}
                    </div>

                    {Array.isArray(codingAgentRun.files_read) && codingAgentRun.files_read.length > 0 && (
                      <div className="font-mono text-[11px] text-muted">
                        <span className="font-bold text-ink">Files read:</span>{" "}
                        {codingAgentRun.files_read.join(", ")}
                      </div>
                    )}

                    {Array.isArray(codingAgentRun.trace) && codingAgentRun.trace.length > 0 && (
                      <div className="space-y-1">
                        <div className="font-mono text-[10px] font-bold uppercase text-muted">
                          Agent Steps
                        </div>
                        <div className="border border-grid rounded-xs bg-paper divide-y divide-grid font-mono text-[10.5px]">
                          {codingAgentRun.trace.map((st, idx) => (
                            <div key={idx} className="px-2.5 py-1.5 flex items-start justify-between gap-2">
                              <span className="font-bold uppercase text-ink shrink-0">{st.step}</span>
                              <span className="text-muted break-words text-right">{st.summary}</span>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {codingAgentRun.diff && <DiffViewer diffText={codingAgentRun.diff} />}

                    {(codingAgentRun.baseline_test_output || codingAgentRun.final_test_output) && (
                      <div className="grid grid-cols-1 gap-2">
                        {codingAgentRun.baseline_test_output && (
                          <div className="space-y-1">
                            <div className="font-mono text-[10px] font-bold uppercase text-muted">
                              Test-First Baseline ({codingAgentRun.baseline_test_passed ? "PASS" : "FAIL reproduced"})
                            </div>
                            <pre className="p-2.5 rounded-xs border border-grid bg-paper font-mono text-[11px] text-ink overflow-x-auto whitespace-pre-wrap break-words m-0">
                              {codingAgentRun.baseline_test_output}
                            </pre>
                          </div>
                        )}
                        {codingAgentRun.final_test_output && (
                          <div className="space-y-1">
                            <div className="font-mono text-[10px] font-bold uppercase text-muted">
                              Final Test Run ({codingAgentRun.final_test_passed ? "PASS" : "FAIL"})
                            </div>
                            <pre className="p-2.5 rounded-xs border border-grid bg-paper font-mono text-[11px] text-ink overflow-x-auto whitespace-pre-wrap break-words m-0">
                              {codingAgentRun.final_test_output}
                            </pre>
                          </div>
                        )}
                      </div>
                    )}

                    {Array.isArray(codingAgentRun.tool_audit_log) && codingAgentRun.tool_audit_log.length > 0 && (
                      <div className="space-y-1">
                        <div className="font-mono text-[10px] font-bold uppercase text-muted">
                          Tool Audit Log ({codingAgentRun.tool_audit_log.length})
                        </div>
                        <div className="border border-grid rounded-xs bg-paper divide-y divide-grid font-mono text-[10.5px] max-h-48 overflow-y-auto">
                          {codingAgentRun.tool_audit_log.map((ev, idx) => (
                            <div key={idx} className="px-2.5 py-1.5 flex items-center justify-between gap-2">
                              <span className="text-ink truncate">
                                <strong>{ev.tool}</strong>
                                {Array.isArray(ev.files) && ev.files.length > 0 ? ` (${ev.files.join(", ")})` : ""}
                                : {ev.result}
                              </span>
                              <span className="text-muted tabular-mono shrink-0">
                                {ev.timestamp ? formatClockTime(ev.timestamp) : ""}
                              </span>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </section>
            )}

            {/* Phase 4: Playwright Visual + Accessibility & API Verification Evidence */}
            {(canRunCodingAgent || verificationReport || verificationError || isVerifying) && (
              <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-3" data-testid="verification-section">
                <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-grid">
                  <div className="flex items-center gap-1.5 font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                    <Eye className="w-3.5 h-3.5 text-ink" strokeWidth={1.6} />
                    <span>Verification Evidence (Playwright &amp; API)</span>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    {verificationReport && (
                      <span
                        className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-xs border font-mono text-[10px] font-bold uppercase ${
                          verificationReport.passed
                            ? "border-sage bg-sage-tint text-sage-ink"
                            : "border-seal bg-seal-tint text-seal-ink"
                        }`}
                      >
                        {verificationReport.passed ? (
                          <CheckCircle2 className="w-3 h-3" strokeWidth={1.8} />
                        ) : (
                          <AlertTriangle className="w-3 h-3" strokeWidth={1.8} />
                        )}
                        <span>{verificationReport.passed ? "VERIFIED PASS" : "VERIFICATION FAILED"}</span>
                      </span>
                    )}
                    {canRunCodingAgent && onVerifyTicket && !isViewerOnly && (
                      <button
                        type="button"
                        disabled={isVerifying}
                        onClick={() => onVerifyTicket(ticket.id)}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded-xs border border-grid bg-paper text-ink hover:border-ink font-mono text-[10px] font-bold uppercase cursor-pointer disabled:opacity-45"
                      >
                        <RefreshCw className={`w-3 h-3 ${isVerifying ? "animate-spin" : ""}`} strokeWidth={1.7} />
                        <span>{isVerifying ? "Verifying..." : verificationReport ? "Re-verify Fix" : "Run Verification"}</span>
                      </button>
                    )}
                  </div>
                </div>

                {isVerifying && (
                  <div className="p-2.5 rounded-xs border border-grid bg-paper font-mono text-xs text-muted">
                    Launching isolated verification servers and running Playwright / API checks...
                  </div>
                )}

                {verificationError && (
                  <div role="alert" className="p-2.5 rounded-xs border border-seal bg-seal-tint font-mono text-[11px] text-seal-ink">
                    {verificationError}
                  </div>
                )}

                {!verificationReport && !isVerifying && !verificationError && (
                  <p className="font-mono text-[11px] text-muted m-0">
                    No verification evidence yet. Run Coding Agent or Verification to capture screenshots &amp; API checks.
                  </p>
                )}

                {verificationReport && (
                  <div className="space-y-3">
                    <div className="p-2.5 rounded-xs border border-grid bg-paper font-mono text-[11px] text-ink">
                      {verificationReport.one_line_summary}
                    </div>

                    <div className="flex flex-wrap items-center gap-2 font-mono text-[10.5px]">
                      <span
                        className={`px-2 py-0.5 rounded-xs border ${
                          axeViolations.length === 0
                            ? "border-sage bg-sage-tint text-sage-ink"
                            : "border-seal bg-seal-tint text-seal-ink font-bold"
                        }`}
                      >
                        Axe A11y Violations: {axeViolations.length}
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded-xs border ${
                          consoleErrors.length === 0
                            ? "border-sage bg-sage-tint text-sage-ink"
                            : "border-seal bg-seal-tint text-seal-ink font-bold"
                        }`}
                      >
                        Console Errors: {consoleErrors.length}
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded-xs border ${
                          failedRequests.length === 0
                            ? "border-sage bg-sage-tint text-sage-ink"
                            : "border-seal bg-seal-tint text-seal-ink font-bold"
                        }`}
                      >
                        Failed Requests: {failedRequests.length}
                      </span>
                    </div>

                    {Array.isArray(verificationReport.screenshots) && verificationReport.screenshots.length > 0 && (
                      <div className="space-y-2">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="font-mono text-[10px] font-bold uppercase text-muted">
                            Before vs After Screenshots
                          </span>
                          <div className="flex items-center gap-1 font-mono text-[10px]">
                            {["all", "390", "1440"].map((vp) => (
                              <button
                                key={vp}
                                type="button"
                                onClick={() => setSelectedViewport(vp)}
                                className={`px-2 py-0.5 rounded-xs border cursor-pointer ${
                                  selectedViewport === vp
                                    ? "border-ink bg-highlighter text-highlighter-ink font-bold"
                                    : "border-grid bg-paper text-muted"
                                }`}
                              >
                                {vp === "all" ? "All" : `${vp}px`}
                              </button>
                            ))}
                          </div>
                        </div>

                        <div className="space-y-2.5">
                          {verificationScreenshots.map((shot, idx) => (
                            <div key={idx} className="p-2.5 rounded-xs border border-grid bg-paper space-y-2">
                              <div className="font-mono text-[10.5px] font-bold text-ink">
                                Page: {shot.page} · Viewport: {shot.viewport}px
                              </div>
                              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                                <div className="space-y-1">
                                  <div className="font-mono text-[10px] uppercase text-muted">Before (Base Branch)</div>
                                  {shot.before_file && !imgErrors[shot.before_file] ? (
                                    /* eslint-disable-next-line @next/next/no-img-element */
                                    <img
                                      src={`/api/evidence/${encodeURIComponent(ticket.id)}/${encodeURIComponent(shot.before_file)}`}
                                      alt={`Before screenshot ${shot.page} at ${shot.viewport}px`}
                                      onError={() => setImgErrors((p) => ({ ...p, [shot.before_file]: true }))}
                                      className="w-full rounded-xs border border-grid bg-sunken object-contain max-h-60"
                                    />
                                  ) : (
                                    <div className="p-4 text-center rounded-xs border border-grid bg-sunken font-mono text-[10px] text-muted">
                                      No before screenshot
                                    </div>
                                  )}
                                </div>
                                <div className="space-y-1">
                                  <div className="font-mono text-[10px] uppercase text-sage-ink font-bold">After (Fix Branch)</div>
                                  {shot.after_file && !imgErrors[shot.after_file] ? (
                                    /* eslint-disable-next-line @next/next/no-img-element */
                                    <img
                                      src={`/api/evidence/${encodeURIComponent(ticket.id)}/${encodeURIComponent(shot.after_file)}`}
                                      alt={`After screenshot ${shot.page} at ${shot.viewport}px`}
                                      onError={() => setImgErrors((p) => ({ ...p, [shot.after_file]: true }))}
                                      className="w-full rounded-xs border border-grid bg-sunken object-contain max-h-60"
                                    />
                                  ) : (
                                    <div className="p-4 text-center rounded-xs border border-grid bg-sunken font-mono text-[10px] text-muted">
                                      After screenshot unavailable
                                    </div>
                                  )}
                                </div>
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {apiChecks.length > 0 && (
                      <div className="space-y-1">
                        <div className="font-mono text-[10px] font-bold uppercase text-muted">
                          Backend Before / After Request Checks
                        </div>
                        <div className="border border-grid rounded-xs bg-paper divide-y divide-grid font-mono text-[10.5px]">
                          {apiChecks.map((chk, idx) => (
                            <div key={idx} className="px-2.5 py-1.5 flex items-center justify-between gap-2">
                              <span className="font-bold text-ink truncate">{chk.path}</span>
                              <span className="text-muted tabular-mono shrink-0">
                                before: {chk.before_status ?? "—"} {"->"} after: {chk.after_status ?? "—"}
                              </span>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {axeViolations.length > 0 && (
                      <div className="space-y-1">
                        <div className="font-mono text-[10px] font-bold uppercase text-seal-ink">
                          Accessibility Violations ({axeViolations.length})
                        </div>
                        <div className="border border-seal rounded-xs bg-seal-tint divide-y divide-grid font-mono text-[10.5px]">
                          {axeViolations.map((v, idx) => (
                            <div key={idx} className="px-2.5 py-1.5 text-seal-ink">
                              <strong>[{v.impact || "issue"}] {v.id}</strong>: {v.description} ({v.page} @ {v.viewport}px)
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {(consoleErrors.length > 0 || failedRequests.length > 0) && (
                      <div className="space-y-1">
                        <div className="font-mono text-[10px] font-bold uppercase text-seal-ink">
                          Console &amp; Network Errors
                        </div>
                        <div className="border border-seal rounded-xs bg-seal-tint p-2.5 font-mono text-[10.5px] text-seal-ink space-y-1 max-h-40 overflow-y-auto">
                          {consoleErrors.map((ce, idx) => (
                            <div key={`ce-${idx}`}>[console {ce.viewport}px] {ce.text}</div>
                          ))}
                          {failedRequests.map((fr, idx) => (
                            <div key={`fr-${idx}`}>[net {fr.status || fr.error}] {fr.url || fr.page}</div>
                          ))}
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </section>
            )}

            {/* Thread Follow-up Messages */}
            {followups.length > 0 && (
              <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-2">
                <div className="flex items-center gap-1.5 font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                  <MessageSquare className="w-3.5 h-3.5 text-ink" strokeWidth={1.6} />
                  <span>Thread Follow-ups ({followups.length})</span>
                </div>
                <div className="space-y-1.5">
                  {followups.map((item, idx) => (
                    <div key={item.external_message_id || idx} className="p-2.5 rounded-xs border border-grid bg-paper space-y-1">
                      <div className="flex items-center justify-between gap-2 font-mono text-[10px] text-muted">
                        <span className="font-bold text-ink">{item.sender_name || item.sender_id}</span>
                        <span className="tabular-mono">{item.timestamp ? formatClockTime(item.timestamp) : ""}</span>
                      </div>
                      <p className="font-sans text-xs text-ink whitespace-pre-wrap break-words leading-snug">
                        {item.text}
                      </p>
                    </div>
                  ))}
                </div>
              </section>
            )}

            {/* Security Flag Alert */}
            {isFlagged && (
              <section
                role="alert"
                className="p-3.5 rounded-xs border border-seal bg-seal-tint space-y-1"
              >
                <div className="flex items-center gap-2 font-mono text-xs font-bold uppercase text-seal-ink">
                  <ShieldAlert className="w-4 h-4" strokeWidth={1.6} />
                  <span>Flagged Untrusted Message</span>
                </div>
                <p className="text-xs text-ink leading-relaxed">
                  {ticket.flag_reason ||
                    "Prompt-injection or unsafe directive detected. Automated execution was blocked."}
                </p>
              </section>
            )}

            {/* 2. Step Timeline */}
            <section className="space-y-2">
              <div className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                Step Timeline
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-1.5">
                {PIPELINE_STEPS.map((st, idx) => {
                  const completed =
                    isApplied ||
                    idx < 4 ||
                    (idx === 4 && (isPendingApproval || isRejected));
                  const active = isPendingApproval && idx === 4;
                  return (
                    <div
                      key={st.key}
                      className={`px-2.5 py-1.5 rounded-xs border font-mono text-[10.5px] ${
                        active
                          ? "border-ink bg-highlighter-wash font-bold text-ink"
                          : completed
                          ? "border-grid bg-raised text-ink"
                          : "border-grid bg-sunken/40 text-muted"
                      }`}
                    >
                      <div className="truncate font-semibold">{st.label}</div>
                      <div className="text-[9.5px] text-muted">
                        {active
                          ? "Awaiting gate"
                          : isApplied && idx >= 5
                          ? "Complete"
                          : completed
                          ? "Done"
                          : "Queued"}
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>

            {/* 3. Root Cause Investigation */}
            <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-1.5">
              <div className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                Investigation Summary
              </div>
              <p className="font-sans text-sm text-ink leading-relaxed break-words">
                {investigationText}
              </p>
            </section>

            {/* 4. Proposed Fix Diff / SQL Patch */}
            {!isFlagged && (unifiedDiff || sqlPatch || fallbackPatchText) && (
              <section className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                    Proposed Fix
                  </span>
                  {copyPayload && (
                    <button
                      type="button"
                      onClick={handleCopyFix}
                      className="inline-flex items-center gap-1 px-2 py-0.5 rounded-xs border border-grid bg-raised font-mono text-[10.5px] text-ink cursor-pointer"
                    >
                      {copiedFix ? (
                        <>
                          <Check className="w-3 h-3 text-sage-ink" strokeWidth={1.8} />
                          <span>Copied</span>
                        </>
                      ) : (
                        <>
                          <Copy className="w-3 h-3" strokeWidth={1.6} />
                          <span>Copy Fix</span>
                        </>
                      )}
                    </button>
                  )}
                </div>

                {unifiedDiff && <DiffViewer diffText={unifiedDiff} />}
                {sqlPatch && <SqlBlock sql={sqlPatch} label="Proposed SQL Remediation" />}
                {!unifiedDiff && !sqlPatch && fallbackPatchText && (
                  <pre className="p-3 rounded-xs border border-grid bg-raised font-mono text-xs text-ink whitespace-pre-wrap break-words">
                    {fallbackPatchText}
                  </pre>
                )}
              </section>
            )}

            {/* 5. Sandbox Before / After Table */}
            {(sandboxRows.length > 0 || (Array.isArray(sandboxDiff.sample_diff) && sandboxDiff.sample_diff.length > 0)) && (
              <section className="space-y-2">
                <div className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                  Sandbox Before / After Verification
                </div>
                {sandboxDiff.fallback_note && (
                  <div className="p-2.5 rounded-xs border border-grid-strong bg-sunken font-mono text-[11px] text-ink leading-relaxed">
                    {sandboxDiff.fallback_note}
                    {sandboxDiff.job_id ? ` (Job: ${sandboxDiff.job_id})` : ""}
                  </div>
                )}
                {sandboxRows.length > 0 && (
                  <DataTable
                    rows={sandboxRows}
                    maxRows={10}
                    title={`Sandbox (${sandboxDiff.target_table || "isolated"})`}
                  />
                )}
                {Array.isArray(sandboxDiff.sample_diff) && sandboxDiff.sample_diff.length > 0 && (
                  <DataTable
                    rows={sandboxDiff.sample_diff}
                    maxRows={5}
                    title="Sandbox Row Sample"
                  />
                )}
              </section>
            )}

            {/* Staging Deploy Proposal & Dispatch Status (Zero Production Path) */}
            {(isStagingProposal || Boolean(deployStatus?.status)) && (
              <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-2" data-testid="staging-deploy-section">
                <div className="flex flex-wrap items-center justify-between gap-2 pb-1.5 border-b border-grid">
                  <span className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                    Staging CI Workflow (No Production Path)
                  </span>
                  <span className="px-2 py-0.5 rounded-xs border border-amber bg-amber-tint font-mono text-[10px] font-bold uppercase text-amber-ink">
                    {deployStatus?.status
                      ? String(deployStatus.status).replace(/_/g, " ")
                      : proposedFix?.dry_run === false
                      ? "STAGING LIVE"
                      : "STAGING DRY-RUN"}
                  </span>
                </div>
                <div className="font-mono text-[11px] text-ink space-y-1">
                  <div>
                    <strong>Environment:</strong> {deployStatus?.environment || proposedFix?.environment || "staging"} (strictly enforced)
                  </div>
                  {(deployStatus?.workflow || proposedFix?.workflow) && (
                    <div>
                      <strong>Workflow:</strong> {deployStatus?.workflow || proposedFix?.workflow} @ {deployStatus?.ref || proposedFix?.ref || "main"}
                    </div>
                  )}
                  {(deployStatus?.rollback_instructions || proposedFix?.rollback_instructions) && (
                    <div className="p-2 rounded-xs border border-grid bg-paper text-[10.5px] text-muted leading-snug">
                      {deployStatus?.rollback_instructions || proposedFix?.rollback_instructions}
                    </div>
                  )}
                </div>
              </section>
            )}

            {/* 6. Deliberate Human-in-the-Loop Approval Gate */}
            {isPendingApproval && (
              <section className="p-4 rounded-xs border-[1.5px] border-seal bg-raised paper-stack space-y-3" data-testid="hitl-approval-gate">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="font-mono text-xs font-bold uppercase tracking-wider text-seal-ink">
                    Human Approval Required
                  </div>
                  <span className="font-mono text-[10.5px] px-2 py-0.5 rounded-xs border border-grid bg-sunken text-ink tabular-mono">
                    Token: {ticket.approval_token || "PENDING"}
                  </span>
                </div>

                <p className="text-xs text-muted leading-relaxed">
                  {isStagingProposal
                    ? "Staging-only CI workflow plan ready. Approving dispatches workflow_dispatch strictly to 'staging' (zero production path exists) and notifies the channel with manual rollback steps."
                    : codingAgentRun?.pr_number
                    ? "Verified PR ready. Review the diff, tests, and verification evidence above. Approving marks the PR ready for human merge on GitHub and notifies the channel."
                    : "Verified on an isolated sandbox without modifying production tables. Review the diff and before/after table above before approving."}
                </p>

                {!authState?.authenticated ? (
                  <div className="p-3 rounded-xs border border-amber bg-amber-tint flex flex-wrap items-center justify-between gap-2">
                    <span className="font-mono text-xs text-amber-ink font-semibold">
                      Sign in as reviewer or admin to approve or reject this ticket. Channels and agents cannot approve.
                    </span>
                    <button
                      type="button"
                      onClick={onOpenLogin}
                      data-testid="gate-signin-btn"
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xs border border-ink bg-ink text-paper font-mono text-xs font-bold cursor-pointer"
                    >
                      <Lock className="w-3.5 h-3.5" strokeWidth={1.7} />
                      <span>Sign In to Review</span>
                    </button>
                  </div>
                ) : !canReview ? (
                  <div
                    role="status"
                    data-testid="viewer-readonly-notice"
                    className="p-3 rounded-xs border border-amber bg-amber-tint font-mono text-xs text-amber-ink font-semibold"
                  >
                    Signed in as &apos;{authState.username}&apos; ({authRole}). Read-only viewer role cannot approve, reject, or dispatch staging deploys (requires reviewer or admin).
                  </div>
                ) : !confirmingApprove ? (
                  <div className="flex flex-wrap items-center gap-2.5">
                    <button
                      type="button"
                      onClick={() => setConfirmingApprove(true)}
                      disabled={isApproving}
                      className="px-4 py-2 rounded-xs border border-seal bg-seal text-seal-on font-mono text-xs font-bold uppercase tracking-wider hover:opacity-90 cursor-pointer disabled:opacity-50"
                    >
                      {isStagingProposal
                        ? "Approve Staging Deploy"
                        : codingAgentRun?.pr_number
                        ? "Approve PR for Merge"
                        : "Approve & Apply Fix"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setShowRejectInput(!showRejectInput)}
                      className="px-3.5 py-2 rounded-xs border border-grid bg-raised text-ink hover:border-seal font-mono text-xs font-semibold cursor-pointer"
                    >
                      Reject
                    </button>
                  </div>
                ) : (
                  <div className="p-3 rounded-xs border border-seal bg-seal-tint space-y-2.5">
                    <div className="font-mono text-xs font-bold text-seal-ink">
                      {isStagingProposal
                        ? `Confirm STAGING deploy dispatch as ${authState.username || "reviewer"} (${authRole || "reviewer"})? Targets strictly 'staging' only.`
                        : codingAgentRun?.pr_number
                        ? `Confirm approval as ${authState.username || "operator"}? Marks PR #${codingAgentRun.pr_number} accepted for human merge and replies on the channel thread.`
                        : "Confirm production commit? This applies the verified remediation and notifies the sender."}
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        onClick={() => onApprove(ticket.id)}
                        disabled={isApproving}
                        className="px-3.5 py-1.5 rounded-xs border border-seal bg-seal text-seal-on font-mono text-xs font-bold uppercase tracking-wider cursor-pointer disabled:opacity-50"
                      >
                        {isApproving
                          ? "Approving..."
                          : isStagingProposal
                          ? "Confirm Staging Dispatch"
                          : codingAgentRun?.pr_number
                          ? "Confirm Approve"
                          : "Confirm Apply"}
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirmingApprove(false)}
                        disabled={isApproving}
                        className="px-3 py-1.5 rounded-xs border border-grid bg-raised text-ink font-mono text-xs cursor-pointer"
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                )}

                {authState?.authenticated && showRejectInput && (
                  <div className="pt-2 border-t border-grid space-y-1.5">
                    <div className="flex flex-col sm:flex-row gap-2">
                      <label htmlFor="reject-reason-input" className="sr-only">
                        Rejection reason (required)
                      </label>
                      <input
                        id="reject-reason-input"
                        type="text"
                        required
                        value={rejectReason}
                        onChange={(e) => setRejectReason(e.target.value)}
                        placeholder="Required rejection reason..."
                        className="flex-1 px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-mono focus:outline-none"
                      />
                      <button
                        type="button"
                        onClick={() => onReject(ticket.id, rejectReason)}
                        disabled={isRejecting || !rejectReason.trim()}
                        className="px-3 py-1.5 rounded-xs border border-seal bg-seal text-seal-on font-mono text-xs font-bold cursor-pointer disabled:opacity-50 shrink-0"
                      >
                        {isRejecting ? "Rejecting..." : "Confirm Reject"}
                      </button>
                    </div>
                    {!rejectReason.trim() && (
                      <div className="font-mono text-[10px] text-seal-ink">
                        A clear rejection reason is required before rejecting.
                      </div>
                    )}
                  </div>
                )}
              </section>
            )}

            {isVerificationFailed && (
              <section role="alert" className="p-3.5 rounded-xs border border-seal bg-seal-tint space-y-1">
                <div className="font-mono text-xs font-bold uppercase text-seal-ink">
                  Verification Failed — Held From Approval
                </div>
                <p className="text-xs text-ink m-0 leading-relaxed">
                  {verificationReport?.one_line_summary || "Verification checks failed. Inspect evidence above and re-run Coding Agent or Verification."}
                </p>
              </section>
            )}

            {/* Applied / Approved / Merged / Closed / Rejected Outcome Seal */}
            {(isApplied || isApprovedAwaitingMerge || isMerged || isClosed || isRejected) && (
              <section className="p-3.5 rounded-xs border border-grid bg-raised flex items-center justify-between gap-3">
                <div className="space-y-0.5">
                  <div className="font-mono text-xs font-bold text-ink">
                    {isMerged
                      ? `Merged on GitHub${ticket.merged_by ? ` by ${ticket.merged_by}` : ""}`
                      : isApprovedAwaitingMerge
                      ? `Approved by ${ticket.approved_by || "operator"} — Awaiting Human Merge in GitHub`
                      : isApplied
                      ? "Remediation Applied & Sender Notified"
                      : isClosed
                      ? "PR Closed in GitHub Without Merging"
                      : "Remediation Rejected by Operator"}
                  </div>
                  <div className="font-mono text-[11px] text-muted">
                    {isMerged
                      ? "Channel thread notified of merged fix."
                      : isApprovedAwaitingMerge
                      ? "Merge PR manually in GitHub; FixDesk polls GitHub automatically to confirm merge."
                      : isApplied
                      ? "Audit trail recorded; production synchronized."
                      : "No changes merged."}
                  </div>
                </div>
                <Stamp
                  variant={
                    isMerged
                      ? "merged"
                      : isApprovedAwaitingMerge || isApplied
                      ? "approved"
                      : isClosed
                      ? "closed"
                      : "rejected"
                  }
                  shape="circle"
                  size="md"
                  animate={stampAnimate}
                />
              </section>
            )}

            {/* Outbound Reply */}
            {ticket.reply_message && (
              <section className="p-3.5 rounded-xs border border-grid bg-raised space-y-1.5">
                <div className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                  Outbound Thread Reply
                </div>
                <p className="font-sans text-xs text-ink leading-relaxed whitespace-pre-wrap break-words">
                  {ticket.reply_message}
                </p>
              </section>
            )}

            {/* Audit Trail */}
            {Array.isArray(ticket.audit_trail) && ticket.audit_trail.length > 0 && (
              <section className="space-y-2">
                <div className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
                  Audit Log
                </div>
                <div className="border border-grid rounded-xs bg-raised divide-y divide-grid font-mono text-[11px]">
                  {ticket.audit_trail.map((entry, idx) => (
                    <div
                      key={entry.id || idx}
                      className="px-3 py-2 flex items-center justify-between gap-2"
                    >
                      <div className="min-w-0">
                        <span className="font-bold text-ink">{entry.action}</span>
                        <span className="text-muted ml-2">by {entry.performed_by}</span>
                      </div>
                      <span className="text-muted tabular-mono shrink-0">
                        {formatClockTime(entry.timestamp)}
                      </span>
                    </div>
                  ))}
                </div>
              </section>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
