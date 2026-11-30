import React from "react";

/**
 * AuthCard — Structured header + body wrapper inside AuthLayout.
 */
export default function AuthCard({ title, subtitle, badge, children }) {
  return (
    <div className="auth3m-card">
      <div className="auth3m-card-header">
        <div>
          {title && <h1 className="account-auth-title">{title}</h1>}
          {subtitle && <p className="account-auth-sub">{subtitle}</p>}
        </div>
        {badge && <div>{badge}</div>}
      </div>
      {children}
    </div>
  );
}
