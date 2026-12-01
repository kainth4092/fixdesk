"use client";

import React, { useState, useEffect } from "react";
import { X, Lock } from "lucide-react";
import { authFetch, setCsrfToken } from "../lib/apiClient";

const API_BASE = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";

export default function AuthModal({
  isOpen = false,
  onClose = () => {},
  onAuthenticated = () => {},
  isConfigured = true,
}) {
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState(null);

  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isOpen, onClose]);

  if (!isOpen) return null;

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!username.trim() || !password) return;
    setIsSubmitting(true);
    setErrorMsg(null);
    try {
      const res = await authFetch(`${API_BASE}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: username.trim(), password }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data?.detail || `Login failed (HTTP ${res.status})`);
      }
      setCsrfToken(data.csrf_token || "");
      setPassword("");
      onAuthenticated({
        authenticated: true,
        username: data.username || username.trim(),
        role: data.role || "admin",
        csrfToken: data.csrf_token || "",
        configured: true,
      });
      onClose();
    } catch (err) {
      setErrorMsg(err?.message || "Could not sign in.");
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-ink/50"
      role="dialog"
      aria-modal="true"
      aria-label="Operator Sign In"
      onClick={onClose}
    >
      <div
        className="w-full max-w-sm border border-ink rounded-xs bg-raised paper-stack-strong overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="px-4 py-3 border-b border-grid bg-sunken flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-mono text-xs font-bold uppercase tracking-wider text-ink">
            <Lock className="w-3.5 h-3.5 text-seal-ink" strokeWidth={1.7} />
            <span>Operator Sign In</span>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close sign in dialog"
            className="p-1 rounded-xs border border-grid bg-paper text-ink cursor-pointer"
          >
            <X className="w-3.5 h-3.5" strokeWidth={1.7} />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="p-4 space-y-3">
          <p className="font-sans text-xs text-muted leading-relaxed">
            Sign in with a <code>reviewer</code> or <code>admin</code> account to approve/reject PRs, run Verification, or dispatch staging deploys. <code>viewer</code> is read-only; <code>admin</code> manages settings, channels, Kill Switch, and repo configs.
          </p>

          {!isConfigured && (
            <div className="p-2.5 rounded-xs border border-amber bg-amber-tint font-mono text-[11px] text-amber-ink leading-relaxed">
              Auth not configured in <code>.env</code>. Run{" "}
              <code>.venv/bin/python3 -m backend.auth --set-password</code> and restart backend.
            </div>
          )}

          {errorMsg && (
            <div role="alert" className="p-2.5 rounded-xs border border-seal bg-seal-tint font-mono text-[11px] text-seal-ink">
              {errorMsg}
            </div>
          )}

          <div>
            <label htmlFor="auth-username" className="block font-mono text-[10.5px] font-bold uppercase text-muted mb-1">
              Username
            </label>
            <input
              id="auth-username"
              type="text"
              autoComplete="username"
              required
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              className="w-full px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-mono focus:outline-none focus:border-ink"
            />
          </div>

          <div>
            <label htmlFor="auth-password" className="block font-mono text-[10.5px] font-bold uppercase text-muted mb-1">
              Password
            </label>
            <input
              id="auth-password"
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full px-2.5 py-1.5 rounded-xs border border-grid bg-paper text-xs text-ink font-mono focus:outline-none focus:border-ink"
            />
          </div>

          <div className="pt-1 flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              className="px-3 py-1.5 rounded-xs border border-grid bg-paper font-mono text-xs text-ink cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={isSubmitting || !password}
              className="px-4 py-1.5 rounded-xs border border-seal bg-seal text-seal-on font-mono text-xs font-bold uppercase tracking-wider cursor-pointer disabled:opacity-50"
            >
              {isSubmitting ? "Signing In..." : "Sign In"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
