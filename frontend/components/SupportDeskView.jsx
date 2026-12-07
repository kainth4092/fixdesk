"use client";

import React, { useState, useEffect, useRef } from "react";
import { RefreshCw, Send, X } from "lucide-react";
import StripBoard from "./StripBoard";
import TicketDetail from "./TicketDetail";
import ChannelStatus from "./ChannelStatus";
import ErrorState from "./ErrorState";
import { authFetch } from "../lib/apiClient";

const API_BASE = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

export default function SupportDeskView({
  onUpdatePendingCount = () => {},
  externalTicketId = null,
  onClearExternalTicket = () => {},
  authState = { authenticated: false, username: null, role: null },
  opsStatus = null,
  onRefreshOps = () => {},
  onOpenLogin = () => {},
}) {
  const [tickets, setTickets] = useState([]);
  const [channels, setChannels] = useState([]);
  const [dlqItems, setDlqItems] = useState([]);
  const [isTogglingKillSwitch, setIsTogglingKillSwitch] = useState(false);
  const [selectedProjectFilter, setSelectedProjectFilter] = useState("all");
  const [isLoadingChannels, setIsLoadingChannels] = useState(false);
  const [channelsError, setChannelsError] = useState(null);
  const [togglingChannelId, setTogglingChannelId] = useState(null);
  const [selectedTicketId, setSelectedTicketId] = useState(null);
  const [selectedTicket, setSelectedTicket] = useState(null);
  const [isSheetOpen, setIsSheetOpen] = useState(false);

  const [isLoadingTickets, setIsLoadingTickets] = useState(false);
  const [isLoadingDetail, setIsLoadingDetail] = useState(false);
  const [loadError, setLoadError] = useState(null);
  const [isSubmittingMessage, setIsSubmittingMessage] = useState(false);
  const [isApproving, setIsApproving] = useState(false);
  const [isRejecting, setIsRejecting] = useState(false);
  const [isRunningCodingAgent, setIsRunningCodingAgent] = useState(false);
  const [codingAgentError, setCodingAgentError] = useState(null);
  const [isVerifying, setIsVerifying] = useState(false);
  const [isSyncingPr, setIsSyncingPr] = useState(false);
  const [verificationError, setVerificationError] = useState(null);
  const [stampAnimate, setStampAnimate] = useState(false);
  const [newTicketIds, setNewTicketIds] = useState([]);

  const [filterCategory, setFilterCategory] = useState("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [notificationBanner, setNotificationBanner] = useState(null);

  // Simulate Client modal
  const [isModalOpen, setIsModalOpen] = useState(false);
  const [customSender, setCustomSender] = useState("Client Operator");
  const [customEmail, setCustomEmail] = useState("client@company.com");
  const [customChannel, setCustomChannel] = useState("telegram");
  const [customChannelLabel, setCustomChannelLabel] = useState("");
  const [customTargetProject, setCustomTargetProject] = useState("");
  const [customMessage, setCustomMessage] = useState("");

  const knownIdsRef = useRef(new Set());
  const mountedRef = useRef(true);

  const pollBackgroundJob = async (jobId) => {
    const cleanId = String(jobId || "").trim();
    if (!cleanId) {
      throw new Error("Missing background job identifier.");
    }
    const maxAttempts = 240;
    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      if (!mountedRef.current) {
        return null;
      }
      const pollRes = await authFetch(`${API_BASE}/ops/jobs/${encodeURIComponent(cleanId)}`);
      if (pollRes.status === 401 || pollRes.status === 403) {
        onOpenLogin();
        throw new Error("Operator sign-in required to check background job.");
      }
      if (!pollRes.ok) {
        const errJson = await pollRes.json().catch(() => null);
        throw new Error(errJson?.detail || `HTTP ${pollRes.status}`);
      }
      const payload = await pollRes.json();
      const job = payload?.job;
      if (job?.status === "completed") {
        return job.result || {};
      }
      if (job?.status === "failed") {
        throw new Error(job.error || "Background job failed.");
      }
    }
    throw new Error("Background job timed out while waiting for completion.");
  };

  const resolveAsyncActionResponse = async (res, authMessage) => {
    if (res.status === 401 || res.status === 403) {
      onOpenLogin();
      throw new Error(authMessage);
    }
    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(errJson?.detail || `HTTP ${res.status}`);
    }
    const data = await res.json();
    if (res.status === 202 || data?.job_id) {
      return pollBackgroundJob(data.job_id);
    }
    return data;
  };

  const fetchDlq = async () => {
    try {
      const res = await fetch(`${API_BASE}/ops/dlq`);
      if (res.ok) {
        const data = await res.json();
        setDlqItems(data.items || []);
      }
    } catch {
      // optional hardening endpoint
    }
  };

  const fetchChannels = async () => {
    setIsLoadingChannels(true);
    setChannelsError(null);
    try {
      const res = await fetch(`${API_BASE}/support/channels`);
      if (!res.ok) {
        throw new Error(`HTTP ${res.status} while loading channels`);
      }
      const data = await res.json();
      setChannels(data.channels || []);
    } catch (e) {
      setChannelsError(e.message || "Could not load channel workers.");
    } finally {
      setIsLoadingChannels(false);
    }
  };

  const fetchTickets = async (silent = false) => {
    if (!silent) setIsLoadingTickets(true);
    setLoadError(null);
    try {
      const res = await fetch(`${API_BASE}/support/tickets`);
      if (!res.ok) {
        throw new Error(`HTTP ${res.status} while loading tickets`);
      }
      const data = await res.json();
      const list = data.tickets || [];

      if (knownIdsRef.current.size > 0) {
        const arrived = list
          .filter((t) => !knownIdsRef.current.has(t.id))
          .map((t) => t.id);
        if (arrived.length > 0) {
          setNewTicketIds(arrived);
          setTimeout(() => setNewTicketIds([]), 400);
        }
      }
      list.forEach((t) => knownIdsRef.current.add(t.id));

      setTickets(list);
      onUpdatePendingCount(
        list.filter((t) => t.status === "fix_ready" && !t.is_flagged).length
      );
    } catch (e) {
      if (!silent) setLoadError(e.message || "Could not load support tickets.");
    } finally {
      setIsLoadingTickets(false);
    }
  };

  const fetchTicketDetail = async (ticketId) => {
    setIsLoadingDetail(true);
    try {
      const res = await fetch(`${API_BASE}/support/tickets/${ticketId}`);
      if (res.ok) {
        const data = await res.json();
        setSelectedTicket(data);
      }
    } catch {
      // keep existing state
    } finally {
      setIsLoadingDetail(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    mountedRef.current = true;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/support/tickets`);
        if (!cancelled && res.ok) {
          const data = await res.json();
          const list = data.tickets || [];
          list.forEach((t) => knownIdsRef.current.add(t.id));
          setTickets(list);
          onUpdatePendingCount(
            list.filter((t) => t.status === "fix_ready" && !t.is_flagged).length
          );
        }
      } catch (e) {
        if (!cancelled) setLoadError(e.message || "Could not load support tickets.");
      }
    })();
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/support/channels`);
        if (!cancelled && res.ok) {
          const data = await res.json();
          setChannels(data.channels || []);
        }
      } catch {
        // ignore
      }
    })();

    (async () => {
      try {
        const res = await fetch(`${API_BASE}/ops/dlq`);
        if (!cancelled && res.ok) {
          const data = await res.json();
          setDlqItems(data.items || []);
        }
      } catch {
        // ignore
      }
    })();

    let pollCount = 0;
    const isDocumentVisible = () =>
      typeof document === "undefined" || document.visibilityState === "visible";

    const runPollCycle = (forceOps = false) => {
      if (cancelled || !isDocumentVisible()) return;
      pollCount += 1;
      fetchTickets(true);
      if (forceOps || pollCount % 2 === 0) {
        fetchChannels();
        fetchDlq();
      }
    };

    const onVisibilityChange = () => {
      if (!cancelled && isDocumentVisible()) {
        runPollCycle(true);
      }
    };

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }

    const timer = setInterval(() => runPollCycle(false), 15000);
    return () => {
      cancelled = true;
      mountedRef.current = false;
      clearInterval(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!externalTicketId) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/support/tickets/${externalTicketId}`);
        if (!cancelled && res.ok) {
          const data = await res.json();
          setSelectedTicketId(externalTicketId);
          setSelectedTicket(data);
          setIsSheetOpen(true);
          setStampAnimate(false);
        }
      } finally {
        if (!cancelled) onClearExternalTicket();
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [externalTicketId]);

  const handleSelectTicket = (ticketId) => {
    setSelectedTicketId(ticketId);
    setStampAnimate(false);
    setIsSheetOpen(true);
    fetchTicketDetail(ticketId);
  };

  const handleToggleChannel = async (channelId, enabled) => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    setTogglingChannelId(channelId);
    try {
      const res = await authFetch(`${API_BASE}/support/channels/${channelId}/toggle`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (res.status === 401) {
        onOpenLogin();
        return;
      }
      if (!res.ok) {
        const errJson = await res.json().catch(() => null);
        setNotificationBanner({
          type: "error",
          text: errJson?.detail || `Channel toggle blocked (HTTP ${res.status}).`,
        });
        return;
      }
      const data = await res.json();
      setChannels(data.channels || []);
    } finally {
      setTogglingChannelId(null);
    }
  };

  const handleToggleKillSwitch = async () => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    const currentlyEnabled = Boolean(opsStatus?.kill_switch?.enabled);
    setIsTogglingKillSwitch(true);
    try {
      const res = await authFetch(`${API_BASE}/ops/kill-switch`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: !currentlyEnabled,
          reason: !currentlyEnabled
            ? `Paused via Support Desk by ${authState.username || "admin"}`
            : "Resumed via Support Desk",
        }),
      });
      if (res.status === 401) {
        onOpenLogin();
        return;
      }
      if (!res.ok) {
        const errJson = await res.json().catch(() => null);
        throw new Error(errJson?.detail || `HTTP ${res.status}`);
      }
      onRefreshOps();
      setNotificationBanner({
        type: "success",
        text: !currentlyEnabled
          ? "Kill Switch enabled: all agent & deploy runs paused."
          : "Kill Switch disabled: agent runs resumed.",
      });
    } catch (err) {
      setNotificationBanner({
        type: "error",
        text: `Kill Switch failed: ${err.message}`,
      });
    } finally {
      setIsTogglingKillSwitch(false);
    }
  };

  const handleDlqAction = async (dlqId, action) => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    try {
      const res = await authFetch(`${API_BASE}/ops/dlq/${encodeURIComponent(dlqId)}/${action}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
      });
      if (res.status === 401) {
        onOpenLogin();
        return;
      }
      if (!res.ok) {
        const errJson = await res.json().catch(() => null);
        throw new Error(errJson?.detail || `HTTP ${res.status}`);
      }
      await fetchDlq();
      await fetchTickets(true);
      onRefreshOps();
    } catch (err) {
      setNotificationBanner({
        type: "error",
        text: `DLQ ${action} failed: ${err.message}`,
      });
    }
  };

  const handleSendMessage = async (msgPayload) => {
    setIsSubmittingMessage(true);
    setNotificationBanner(null);
    try {
      const res = await fetch(`${API_BASE}/support/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(msgPayload),
      });
      if (!res.ok) {
        const errJson = await res.json().catch(() => null);
        throw new Error(errJson?.detail || `HTTP ${res.status}`);
      }
      const newTicket = await res.json();
      setIsModalOpen(false);
      setCustomMessage("");
      setNewTicketIds([newTicket.id]);
      setTimeout(() => setNewTicketIds([]), 400);
      await fetchTickets(true);
      setSelectedTicketId(newTicket.id);
      setSelectedTicket(newTicket);
      setIsSheetOpen(true);
      setNotificationBanner({
        type: "success",
        text: `Strip #${newTicket.id} logged and triaged.`,
      });
    } catch (err) {
      setNotificationBanner({
        type: "error",
        text: `Dispatch failed: ${err.message}`,
      });
    } finally {
      setIsSubmittingMessage(false);
    }
  };

  const handleApprove = async (ticketId) => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    setIsApproving(true);
    setNotificationBanner(null);
    try {
      const res = await authFetch(`${API_BASE}/support/tickets/${ticketId}/approve`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (res.status === 401) {
        onOpenLogin();
        throw new Error("Operator sign-in required for approval.");
      }
      if (res.status === 403) {
        const errJson = await res.json().catch(() => null);
        throw new Error(errJson?.detail || "Permission denied for your role.");
      }
      if (!res.ok) {
        const errJson = await res.json().catch(() => null);
        throw new Error(errJson?.detail || `HTTP ${res.status}`);
      }
      const data = await res.json();
      setStampAnimate(true);
      setSelectedTicket(data.ticket);
      setNotificationBanner({
        type: "success",
        text: data.message || `Ticket #${ticketId} approved.`,
      });
      await fetchTickets(true);
    } catch (err) {
      setNotificationBanner({
        type: "error",
        text: `Approval failed: ${err.message}`,
      });
    } finally {
      setIsApproving(false);
    }
  };

  const handleReject = async (ticketId, reason) => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    const cleanReason = String(reason || "").trim();
    if (!cleanReason) {
      setNotificationBanner({
        type: "error",
        text: "Rejection reason is required.",
      });
      return;
    }
    setIsRejecting(true);
    setNotificationBanner(null);
    try {
      const res = await authFetch(`${API_BASE}/support/tickets/${ticketId}/reject`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: cleanReason }),
      });
      if (res.status === 401) {
        onOpenLogin();
        throw new Error("Operator sign-in required for rejection.");
      }
      if (res.status === 403) {
        const errJson = await res.json().catch(() => null);
        throw new Error(errJson?.detail || "Permission denied for your role.");
      }
      if (!res.ok) {
        const errJson = await res.json().catch(() => null);
        throw new Error(errJson?.detail || `HTTP ${res.status}`);
      }
      const data = await res.json();
      setStampAnimate(true);
      setSelectedTicket(data.ticket);
      setNotificationBanner({
        type: "success",
        text: `Ticket #${ticketId} marked rejected.`,
      });
      await fetchTickets(true);
    } catch (err) {
      setNotificationBanner({
        type: "error",
        text: `Rejection failed: ${err.message}`,
      });
    } finally {
      setIsRejecting(false);
    }
  };

  const handleRunCodingAgent = async (ticketId, allowProtectedPaths = false) => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    setIsRunningCodingAgent(true);
    setCodingAgentError(null);
    try {
      const res = await authFetch(`${API_BASE}/support/tickets/${ticketId}/coding-agent?async_job=true`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ allow_protected_paths: Boolean(allowProtectedPaths) }),
      });
      const data = await resolveAsyncActionResponse(res, "Operator sign-in required to run Coding Agent.");
      if (!data || !mountedRef.current) return;
      if (data.ticket) setSelectedTicket(data.ticket);
      const run = data.coding_agent_run || {};
      if (run.budget_stopped || run.status === "refused" || run.status === "needs_human") {
        setCodingAgentError(run.stop_reason || `Coding Agent stopped (${run.status}).`);
      } else if (data.ticket?.status === "verification_failed") {
        setNotificationBanner({
          type: "error",
          text: `Coding Agent finished but verification failed on PR #${run.pr_number || ""}.`,
        });
      } else if (run.pr_url) {
        setNotificationBanner({
          type: run.status === "tests_failing" ? "error" : "success",
          text: `Coding Agent finished (${data.ticket?.status || run.status}): PR #${run.pr_number || ""} on ${run.branch_name || ""}`,
        });
      }
      await fetchTickets(true);
    } catch (err) {
      if (mountedRef.current) setCodingAgentError(err.message || "Coding Agent request failed.");
    } finally {
      if (mountedRef.current) setIsRunningCodingAgent(false);
    }
  };

  const handleVerifyTicket = async (ticketId) => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    setIsVerifying(true);
    setVerificationError(null);
    try {
      const res = await authFetch(`${API_BASE}/support/tickets/${ticketId}/verify?async_job=true`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
      });
      const data = await resolveAsyncActionResponse(res, "Operator sign-in required to verify fixes.");
      if (!data || !mountedRef.current) return;
      if (data.ticket) setSelectedTicket(data.ticket);
      setNotificationBanner({
        type: data.status === "PASS" ? "success" : "error",
        text: `Verification ${data.status}: ${data.verification_report?.one_line_summary || ""}`,
      });
      await fetchTickets(true);
    } catch (err) {
      if (mountedRef.current) setVerificationError(err.message || "Verification run failed.");
    } finally {
      if (mountedRef.current) setIsVerifying(false);
    }
  };

  const handleSyncPr = async (ticketId) => {
    if (!authState?.authenticated) {
      onOpenLogin();
      return;
    }
    setIsSyncingPr(true);
    try {
      const res = await authFetch(`${API_BASE}/support/tickets/${ticketId}/sync-pr`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
      });
      if (res.status === 401 || res.status === 403) {
        onOpenLogin();
        return;
      }
      if (res.ok) {
        const data = await res.json();
        if (data.ticket) setSelectedTicket(data.ticket);
        await fetchTickets(true);
      }
    } finally {
      setIsSyncingPr(false);
    }
  };

  const projectNames = Array.from(
    new Set(tickets.map((t) => t.target_project).filter(Boolean))
  ).sort();
  const visibleTickets =
    selectedProjectFilter === "all"
      ? tickets
      : tickets.filter((t) => t.target_project === selectedProjectFilter);

  const pendingCount = visibleTickets.filter(
    (t) => t.status === "fix_ready" && !t.is_flagged
  ).length;
  const appliedCount = visibleTickets.filter(
    (t) => t.status === "done" || t.status === "approved" || t.status === "merged"
  ).length;
  const fixRate =
    visibleTickets.length > 0 ? `${Math.round((appliedCount / visibleTickets.length) * 100)}%` : "—";
  const isAdmin = String(authState?.role || "").toLowerCase() === "admin";
  const killSwitchEnabled = Boolean(opsStatus?.kill_switch?.enabled);
  const aiBudget = opsStatus?.ai_budget || null;

  return (
    <div className="w-full max-w-6xl mx-auto space-y-4 pb-16">
      {/* Control Header & Fixed Telemetry Strip */}
      <section className="border border-grid rounded-xs bg-raised p-4 paper-stack space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2 pb-2.5 border-b border-grid">
          <div>
            <div className="font-mono text-[10.5px] font-bold uppercase tracking-wider text-muted">
              Flight-Strip Traffic Board
            </div>
            <h1 className="font-serif text-2xl font-semibold text-ink">
              Support Desk &amp; Remediation
            </h1>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {projectNames.length > 1 && (
              <label className="inline-flex items-center gap-1.5 font-mono text-[11px] text-muted">
                <span>Repo:</span>
                <select
                  aria-label="Filter tickets by project"
                  value={selectedProjectFilter}
                  onChange={(e) => setSelectedProjectFilter(e.target.value)}
                  className="px-2 py-1 rounded-xs border border-grid bg-paper text-ink font-mono text-[11px]"
                >
                  <option value="all">All Repos</option>
                  {projectNames.map((pName) => (
                    <option key={pName} value={pName}>
                      {pName}
                    </option>
                  ))}
                </select>
              </label>
            )}

            <button
              type="button"
              data-testid="kill-switch-toggle"
              disabled={isTogglingKillSwitch || (authState?.authenticated && !isAdmin)}
              onClick={handleToggleKillSwitch}
              className={`inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xs border font-mono text-xs font-bold cursor-pointer disabled:opacity-45 ${
                killSwitchEnabled
                  ? "border-seal bg-seal text-seal-on"
                  : "border-grid bg-paper text-ink hover:border-seal"
              }`}
              title={
                authState?.authenticated && !isAdmin
                  ? "Admin role required to toggle Kill Switch"
                  : "Pause or resume all automated agent and deploy runs"
              }
            >
              <span>{killSwitchEnabled ? "Kill Switch: PAUSED" : "Kill Switch: ARMED"}</span>
            </button>

            <button
              type="button"
              onClick={() => {
                fetchTickets();
                fetchChannels();
                fetchDlq();
                onRefreshOps();
              }}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-ink hover:border-ink font-mono text-xs font-semibold cursor-pointer"
            >
              <RefreshCw
                className={`w-3.5 h-3.5 ${isLoadingTickets ? "animate-spin" : ""}`}
                strokeWidth={1.6}
              />
              <span>Refresh</span>
            </button>
          </div>
        </div>

        {aiBudget && (
          <div className="px-2.5 py-1.5 rounded-xs border border-grid bg-paper flex flex-wrap items-center justify-between gap-2 font-mono text-[10.5px] text-muted">
            <span>
              Daily AI Budget: <strong className="text-ink">{aiBudget.requests_used}/{aiBudget.request_limit} reqs</strong> ·{" "}
              <strong className="text-ink">{aiBudget.tokens_used}/{aiBudget.token_limit} tokens</strong> ·{" "}
              <strong className="text-ink">${Number(aiBudget.estimated_cost_usd || 0).toFixed(4)}/${Number(aiBudget.cost_limit_usd || 5).toFixed(2)} USD</strong>
            </span>
            <span className="uppercase font-bold text-ink">
              Alert: {aiBudget.alert_level || "ok"}
            </span>
          </div>
        )}

        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
          <div className="p-2.5 rounded-xs border border-grid bg-paper">
            <div className="font-mono text-[10px] uppercase tracking-wider text-muted font-bold">
              Active Strips
            </div>
            <div className="font-mono text-xl font-bold text-ink tabular-mono mt-1">
              {tickets.length}
            </div>
          </div>

          <div className="p-2.5 rounded-xs border border-grid bg-paper">
            <div className="font-mono text-[10px] uppercase tracking-wider text-muted font-bold">
              Needs Review
            </div>
            <div className="font-mono text-xl font-bold text-seal-ink tabular-mono mt-1">
              {pendingCount}
            </div>
          </div>

          <div className="p-2.5 rounded-xs border border-grid bg-paper">
            <div className="font-mono text-[10px] uppercase tracking-wider text-muted font-bold">
              Applied Rate
            </div>
            <div className="font-mono text-xl font-bold text-sage-ink tabular-mono mt-1">
              {fixRate}
            </div>
          </div>

          <div className="p-2.5 rounded-xs border border-grid bg-paper">
            <div className="font-mono text-[10px] uppercase tracking-wider text-muted font-bold">
              Sandbox Latency
            </div>
            <div className="font-mono text-xl font-bold text-ink tabular-mono mt-1">
              {selectedTicket?.sandbox_diff?.latency
                ? `${selectedTicket.sandbox_diff.latency}s`
                : "—"}
            </div>
          </div>
        </div>
      </section>

      {loadError && (
        <ErrorState
          title="Support Desk Unavailable"
          message={loadError}
          onRetry={() => fetchTickets()}
        />
      )}

      {notificationBanner && (
        <div
          role="status"
          className={`px-3.5 py-2.5 rounded-xs border flex items-center justify-between gap-2 font-mono text-xs ${
            notificationBanner.type === "success"
              ? "border-sage bg-sage-tint text-sage-ink"
              : "border-seal bg-seal-tint text-seal-ink"
          }`}
        >
          <span>{notificationBanner.text}</span>
          <button
            type="button"
            onClick={() => setNotificationBanner(null)}
            className="underline font-bold cursor-pointer"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Flight Strip Board */}
      <StripBoard
        tickets={visibleTickets}
        selectedTicketId={selectedTicketId}
        newTicketIds={newTicketIds}
        filterCategory={filterCategory}
        onChangeCategory={setFilterCategory}
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        onSelectTicket={handleSelectTicket}
        onOpenNewTicketModal={() => setIsModalOpen(true)}
        isLoading={isLoadingTickets}
      />

      {/* Channels Panel */}
      <ChannelStatus
        channels={channels}
        isLoading={isLoadingChannels}
        error={channelsError}
        onRetry={fetchChannels}
        togglingChannelId={togglingChannelId}
        onToggleChannel={handleToggleChannel}
        canManageChannels={!authState?.authenticated || isAdmin}
      />

      {/* Dead-Letter Queue (DLQ) Panel */}
      {dlqItems.length > 0 && (
        <section
          aria-label="Dead-letter queue"
          data-testid="dlq-section"
          className="border border-grid rounded-xs bg-raised p-3.5 space-y-2.5"
        >
          <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-grid">
            <span className="font-mono text-xs font-bold uppercase tracking-wider text-seal-ink">
              Dead-Letter Queue ({dlqItems.length})
            </span>
            <span className="font-mono text-[10.5px] text-muted">
              Failed channel messages (Admin retry / dismiss)
            </span>
          </div>
          <div className="space-y-2">
            {dlqItems.slice(0, 10).map((item) => (
              <div
                key={item.id}
                className="p-2.5 rounded-xs border border-grid bg-paper flex flex-wrap items-center justify-between gap-2 font-mono text-[11px]"
              >
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="font-bold text-ink">
                    {item.id} · {item.channel} · [{item.status}] (attempts: {item.attempts})
                  </div>
                  <div className="text-seal-ink break-words">{item.error_message}</div>
                </div>
                {item.status === "pending" && isAdmin && (
                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={() => handleDlqAction(item.id, "retry")}
                      className="px-2.5 py-1 rounded-xs border border-ink bg-ink text-paper text-[10px] font-bold uppercase cursor-pointer"
                    >
                      Retry
                    </button>
                    <button
                      type="button"
                      onClick={() => handleDlqAction(item.id, "dismiss")}
                      className="px-2 py-1 rounded-xs border border-grid bg-raised text-ink text-[10px] cursor-pointer"
                    >
                      Dismiss
                    </button>
                  </div>
                )}
              </div>
            ))}
          </div>
        </section>
      )}

      {/* Ticket Detail Sheet */}
      <TicketDetail
        key={selectedTicket?.id || "empty"}
        ticket={selectedTicket}
        isOpen={isSheetOpen}
        isLoading={isLoadingDetail}
        onClose={() => {
          setIsSheetOpen(false);
          setCodingAgentError(null);
          setVerificationError(null);
        }}
        onApprove={handleApprove}
        onReject={handleReject}
        onRunCodingAgent={handleRunCodingAgent}
        onVerifyTicket={handleVerifyTicket}
        onSyncPr={handleSyncPr}
        authState={authState}
        onOpenLogin={onOpenLogin}
        isApproving={isApproving}
        isRejecting={isRejecting}
        isRunningCodingAgent={isRunningCodingAgent}
        isVerifying={isVerifying}
        isSyncingPr={isSyncingPr}
        codingAgentError={codingAgentError}
        verificationError={verificationError}
        stampAnimate={stampAnimate}
      />

      {/* Simulate Client Modal */}
      {isModalOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-ink/45"
          role="dialog"
          aria-modal="true"
          aria-label="Simulate client problem report"
          onClick={() => setIsModalOpen(false)}
        >
          <div
            className="w-full max-w-lg rounded-xs border border-ink bg-raised paper-stack-strong p-5 space-y-4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between pb-2.5 border-b border-grid">
              <h2 className="font-serif text-lg font-semibold text-ink">
                Simulate Client Report
              </h2>
              <button
                type="button"
                onClick={() => setIsModalOpen(false)}
                className="p-1 rounded-xs border border-grid text-muted hover:text-ink cursor-pointer"
                aria-label="Close modal"
              >
                <X className="w-4 h-4" strokeWidth={1.6} />
              </button>
            </div>

            <div className="space-y-3">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <div>
                  <label
                    htmlFor="sim-sender"
                    className="block font-mono text-[10px] font-bold uppercase tracking-wider text-muted mb-1"
                  >
                    Sender Name
                  </label>
                  <input
                    id="sim-sender"
                    type="text"
                    value={customSender}
                    onChange={(e) => setCustomSender(e.target.value)}
                    className="w-full px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-sans focus:outline-none"
                  />
                </div>

                <div>
                  <label
                    htmlFor="sim-channel"
                    className="block font-mono text-[10px] font-bold uppercase tracking-wider text-muted mb-1"
                  >
                    Channel
                  </label>
                  <select
                    id="sim-channel"
                    value={customChannel}
                    onChange={(e) => setCustomChannel(e.target.value)}
                    className="w-full px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-mono focus:outline-none"
                  >
                    <option value="telegram">Telegram</option>
                    <option value="simulated">Simulated</option>
                    <option value="slack">Slack</option>
                    <option value="email">Email</option>
                    <option value="webhook">Webhook</option>
                    <option value="teams">Microsoft Teams</option>
                    <option value="custom">Custom label...</option>
                  </select>
                </div>
              </div>

              {customChannel === "custom" && (
                <div>
                  <label
                    htmlFor="sim-channel-custom"
                    className="block font-mono text-[10px] font-bold uppercase tracking-wider text-muted mb-1"
                  >
                    Custom Channel Label
                  </label>
                  <input
                    id="sim-channel-custom"
                    type="text"
                    value={customChannelLabel}
                    onChange={(e) => setCustomChannelLabel(e.target.value)}
                    placeholder="e.g. discord, pagerduty, mobile-app"
                    className="w-full px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-mono focus:outline-none"
                  />
                </div>
              )}

              <div>
                <label
                  htmlFor="sim-email"
                  className="block font-mono text-[10px] font-bold uppercase tracking-wider text-muted mb-1"
                >
                  Sender Email
                </label>
                <input
                  id="sim-email"
                  type="email"
                  value={customEmail}
                  onChange={(e) => setCustomEmail(e.target.value)}
                  className="w-full px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-mono focus:outline-none"
                />
              </div>

              <div>
                <label
                  htmlFor="sim-target-project"
                  className="block font-mono text-[10px] font-bold uppercase tracking-wider text-muted mb-1"
                >
                  Target Project (Optional, from projects.yaml)
                </label>
                <input
                  id="sim-target-project"
                  type="text"
                  value={customTargetProject}
                  onChange={(e) => setCustomTargetProject(e.target.value)}
                  placeholder="fixdesk (allowed repo from projects.yaml)"
                  className="w-full px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-mono focus:outline-none"
                />
              </div>

              <div>
                <label
                  htmlFor="sim-message"
                  className="block font-mono text-[10px] font-bold uppercase tracking-wider text-muted mb-1"
                >
                  Problem Report
                </label>
                <textarea
                  id="sim-message"
                  rows={4}
                  value={customMessage}
                  onChange={(e) => setCustomMessage(e.target.value)}
                  placeholder="Describe a data inconsistency, policy inquiry, or calculation defect..."
                  className="w-full p-2.5 rounded-xs border border-grid bg-paper text-xs text-ink placeholder:text-muted font-sans focus:outline-none"
                />
              </div>

              <button
                type="button"
                disabled={isSubmittingMessage || !customMessage.trim()}
                onClick={() =>
                  handleSendMessage({
                    client_name: customSender,
                    sender: customSender,
                    client_email: customEmail,
                    sender_email: customEmail,
                    channel:
                      customChannel === "custom"
                        ? (customChannelLabel || "custom").trim().toLowerCase()
                        : customChannel,
                    target_project: customTargetProject.trim() || undefined,
                    message: customMessage.trim(),
                  })
                }
                className="w-full py-2 rounded-xs border border-ink bg-ink text-paper font-mono text-xs font-bold uppercase tracking-wider hover:opacity-90 disabled:opacity-40 cursor-pointer inline-flex items-center justify-center gap-2"
              >
                <Send className="w-3.5 h-3.5" strokeWidth={1.6} />
                <span>
                  {isSubmittingMessage ? "Triaging..." : "Dispatch to Support Desk"}
                </span>
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
