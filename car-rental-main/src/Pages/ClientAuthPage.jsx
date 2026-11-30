import React, { useState, useEffect } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useTranslation } from "../context/LanguageContext";
import { API_BASE } from "../config/api";
import { googleLogin } from "../firebase";
import {
  getClientSessionToken,
  getCurrentClient,
  setCurrentClient,
  setClientSessionToken,
  stripSensitiveClientFields,
} from "../utils/customerAccounts";
import {
  AuthLayout,
  AuthCard,
  OTPInput,
  PasswordInput,
  PasswordStrengthIndicator,
  AuthLoadingState,
  AuthErrorMessage,
  AuthSuccessMessage,
  ResendCountdown,
  EmailVerificationStatus,
} from "../components/auth";

/**
 * Complete Client Portal Authentication Screens:
 *   /client/login
 *   /client/register
 *   /client/verify-email
 *   /client/forgot-password
 *   /client/reset-password
 *   /client/change-password
 */
function ClientAuthPage({ mode = "login" }) {
  const { lang } = useTranslation();
  const isFr = lang === "fr";
  const L = (fr, en) => (isFr ? fr : en);
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams] = useSearchParams();

  const existingClient = getCurrentClient();
  const initialEmail =
    location.state?.email ||
    searchParams.get("email") ||
    existingClient?.email ||
    "";

  // Login state
  const [identifier, setIdentifier] = useState("");
  const [password, setPassword] = useState("");
  const [rememberMe, setRememberMe] = useState(true);

  // Register state
  const [fullName, setFullName] = useState("");
  const [regEmail, setRegEmail] = useState("");
  const [regPhone, setRegPhone] = useState("");
  const [regPassword, setRegPassword] = useState("");
  const [regConfirm, setRegConfirm] = useState("");
  const [termsAccepted, setTermsAccepted] = useState(false);

  // Verify email state
  const [verifyEmail, setVerifyEmail] = useState(initialEmail);
  const [verifyCode, setVerifyCode] = useState("");
  const [countdown, setCountdown] = useState(mode === "verify" ? 60 : 0);
  const [resendBusy, setResendBusy] = useState(false);
  const [editingEmail, setEditingEmail] = useState(false);
  const [newEmailInput, setNewEmailInput] = useState("");

  // Forgot & Reset password state
  const [forgotEmail, setForgotEmail] = useState(initialEmail);
  const [resetEmail, setResetEmail] = useState(initialEmail);
  const [resetCode, setResetCode] = useState(searchParams.get("code") || "");
  const [tokenValidated, setTokenValidated] = useState(false);
  const [newPassword, setNewPassword] = useState("");
  const [confirmNewPassword, setConfirmNewPassword] = useState("");

  // Change password state
  const [currentPassword, setCurrentPassword] = useState("");
  const [changeNewPassword, setChangeNewPassword] = useState("");
  const [changeConfirmPassword, setChangeConfirmPassword] = useState("");

  // Shared UI state
  const [loading, setLoading] = useState(false);
  const [googleBusy, setGoogleBusy] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState(location.state?.notice || "");

  useEffect(() => {
    setError("");
    if (location.state?.notice) {
      setSuccess(location.state.notice);
    } else {
      setSuccess("");
    }
    const active = getCurrentClient();
    if (active && (mode === "login" || mode === "register")) {
      navigate("/account/dashboard", { replace: true });
    }
    if (!active && mode === "change-password") {
      navigate("/client/login", { replace: true });
    }
    if (mode === "verify" && !verifyEmail && active?.email) {
      setVerifyEmail(active.email);
    }
  }, [mode, navigate, location.state, verifyEmail]);

  const finishClientSession = (data, remember) => {
    if (data?.token) {
      setClientSessionToken(data.token, Boolean(remember));
    }
    const clean = stripSensitiveClientFields(data.client);
    setCurrentClient(clean);
    try {
      localStorage.setItem("3m_vip_account", JSON.stringify(clean));
    } catch (_) {}
  };

  // ── 1. LOGIN ───────────────────────────────────────────────────────────────
  const handleLoginSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    if (!identifier.trim() || !password) {
      setError(L("Veuillez saisir votre e-mail/téléphone et votre mot de passe.", "Please enter your email/phone and password."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ identifier: identifier.trim(), password, rememberMe }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data?.client) {
        setError(data?.error || L("Identifiant ou mot de passe incorrect.", "Invalid email or password."));
        return;
      }
      finishClientSession(data, rememberMe);
      if (data.client.email && data.client.emailVerified === false) {
        navigate("/client/verify-email", {
          replace: true,
          state: {
            email: data.client.email,
            notice: L("Connecté. Veuillez vérifier votre adresse e-mail pour sécuriser votre compte.", "Signed in. Please verify your email address to secure your account."),
          },
        });
      } else {
        navigate("/account/dashboard", { replace: true });
      }
    } catch (_) {
      setError(L("Erreur réseau. Veuillez réessayer.", "Network error. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  // ── 2. GOOGLE LOGIN ────────────────────────────────────────────────────────
  const handleGoogleAuth = async () => {
    setError("");
    setSuccess("");
    setGoogleBusy(true);
    try {
      const user = await googleLogin();
      const gEmail = (user?.email || user?.providerData?.[0]?.email || "").trim().toLowerCase();
      const gName = (user?.displayName || user?.providerData?.[0]?.displayName || "").trim();
      const gPhoto = user?.photoURL || user?.providerData?.[0]?.photoURL || "";
      const res = await fetch(`${API_BASE}/client/auth/google`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          uid: user?.uid || "",
          email: gEmail,
          name: gName,
          photoURL: gPhoto,
          rememberMe: true,
          language: lang,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data?.client) {
        setError(data?.error || L("La connexion Google a échoué.", "Google sign-in failed."));
        return;
      }
      finishClientSession(data, true);
      navigate("/account/dashboard", { replace: true });
    } catch (err) {
      if (err?.code !== "auth/popup-closed-by-user") {
        setError(L("Connexion Google indisponible. Utilisez votre e-mail et mot de passe.", "Google sign-in unavailable. Please use email and password."));
      }
    } finally {
      setGoogleBusy(false);
    }
  };

  // ── 3. REGISTRATION ────────────────────────────────────────────────────────
  const handleRegisterSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    if (fullName.trim().length < 2) {
      setError(L("Veuillez indiquer votre nom complet (au moins 2 caractères).", "Please enter your full name (at least 2 characters)."));
      return;
    }
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(regEmail.trim())) {
      setError(L("Veuillez saisir une adresse e-mail valide.", "Please enter a valid email address."));
      return;
    }
    if (regPhone.replace(/\D/g, "").length < 8) {
      setError(L("Veuillez saisir un numéro de téléphone valide.", "Please enter a valid phone number."));
      return;
    }
    if (regPassword.length < 8 || !/[A-Za-z]/.test(regPassword) || !/\d/.test(regPassword)) {
      setError(L("Le mot de passe doit contenir au moins 8 caractères avec des lettres et des chiffres.", "Password must be at least 8 characters with letters and numbers."));
      return;
    }
    if (regPassword !== regConfirm) {
      setError(L("Les deux mots de passe ne correspondent pas.", "Passwords do not match."));
      return;
    }
    if (!termsAccepted) {
      setError(L("Veuillez accepter les conditions générales d'utilisation.", "Please accept the Terms & Conditions."));
      return;
    }

    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/register`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          fullName: fullName.trim(),
          email: regEmail.trim().toLowerCase(),
          phone: regPhone.trim(),
          password: regPassword,
          confirmPassword: regConfirm,
          termsAccepted,
          rememberMe,
          language: lang,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data?.client) {
        setError(data?.error || L("Impossible de créer le compte.", "Could not create account."));
        return;
      }
      finishClientSession(data, rememberMe);
      setVerifyEmail(data.client.email);
      setCountdown(60);
      navigate("/client/verify-email", {
        replace: true,
        state: {
          email: data.client.email,
          notice: data.emailSent
            ? L("Compte créé ! Un code de vérification à 6 chiffres vient d'être envoyé à votre e-mail.", "Account created! A 6-digit verification code has been sent to your email.")
            : L("Compte créé. Cliquez sur « Renvoyer le code » si vous n'avez pas reçu l'e-mail.", "Account created. Click 'Resend OTP' if you didn't receive the email."),
        },
      });
    } catch (_) {
      setError(L("Erreur réseau. Veuillez réessayer.", "Network error. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  // ── 4. EMAIL VERIFICATION (OTP + RESEND + CHANGE EMAIL) ───────────────────
  const handleVerifyEmail = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    if (verifyCode.replace(/\D/g, "").length !== 6) {
      setError(L("Veuillez saisir le code complet à 6 chiffres.", "Please enter the full 6-digit code."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/verify-email`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: verifyEmail.trim().toLowerCase(), code: verifyCode.trim() }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.error || L("Code de vérification invalide ou expiré.", "Invalid or expired verification code."));
        return;
      }
      if (data.client) {
        setCurrentClient(stripSensitiveClientFields(data.client));
      }
      setSuccess(L("Adresse e-mail vérifiée avec succès ! Redirection...", "Email address verified successfully! Redirecting..."));
      setTimeout(() => navigate("/account/dashboard", { replace: true }), 900);
    } catch (_) {
      setError(L("Erreur réseau. Veuillez réessayer.", "Network error. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  const handleResendOtp = async () => {
    if (!verifyEmail || countdown > 0 || resendBusy) return;
    setError("");
    setSuccess("");
    setResendBusy(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/resend-verification`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: verifyEmail.trim().toLowerCase(), language: lang }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (data?.retryAfterSeconds) setCountdown(Number(data.retryAfterSeconds));
        setError(data?.error || L("Impossible de renvoyer le code.", "Could not resend code."));
        return;
      }
      setCountdown(60);
      setVerifyCode("");
      setSuccess(L("Un nouveau code à 6 chiffres a été envoyé à votre adresse e-mail.", "A new 6-digit verification code has been sent to your email."));
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setResendBusy(false);
    }
  };

  const handleChangeEmailSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    const cleanNew = newEmailInput.trim().toLowerCase();
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(cleanNew)) {
      setError(L("Veuillez saisir une nouvelle adresse e-mail valide.", "Please enter a valid new email address."));
      return;
    }
    const token = getClientSessionToken();
    if (!token) {
      setError(L("Session expirée. Veuillez vous reconnecter.", "Session expired. Please sign in again."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/change-email`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({ newEmail: cleanNew, language: lang }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (data?.retryAfterSeconds) setCountdown(Number(data.retryAfterSeconds));
        setError(data?.error || L("Impossible de modifier l'adresse e-mail.", "Could not update email address."));
        return;
      }
      if (data.client) setCurrentClient(stripSensitiveClientFields(data.client));
      setVerifyEmail(cleanNew);
      setEditingEmail(false);
      setNewEmailInput("");
      setVerifyCode("");
      setCountdown(60);
      setSuccess(
        data.emailSent
          ? L(`Adresse mise à jour vers ${cleanNew}. Un nouveau code a été envoyé.`, `Email updated to ${cleanNew}. A new verification code was sent.`)
          : L(`Adresse mise à jour vers ${cleanNew}.`, `Email updated to ${cleanNew}.`)
      );
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setLoading(false);
    }
  };

  // ── 5. FORGOT PASSWORD ─────────────────────────────────────────────────────
  const handleForgotSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    const clean = forgotEmail.trim().toLowerCase();
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(clean)) {
      setError(L("Veuillez saisir une adresse e-mail valide.", "Please enter a valid email address."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/forgot-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: clean, language: lang }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.error || L("Impossible de traiter votre demande.", "Could not process request."));
        return;
      }
      setResetEmail(clean);
      setSuccess(
        L(
          "Si un compte correspond à cette adresse, un code de réinitialisation vient d'être envoyé par e-mail.",
          "If an account matches this email, a password reset code has been sent."
        )
      );
      setTimeout(() => {
        navigate("/client/reset-password", {
          state: {
            email: clean,
            notice: L("Saisissez le code reçu par e-mail pour définir votre nouveau mot de passe.", "Enter the code sent to your email to set your new password."),
          },
        });
      }, 1000);
    } catch (_) {
      setError(L("Erreur réseau. Veuillez réessayer.", "Network error. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  // ── 6. RESET PASSWORD (VALIDATE CODE + UPDATE PASSWORD) ────────────────────
  const handleValidateResetToken = async () => {
    setError("");
    setSuccess("");
    if (!resetEmail.trim() || resetCode.replace(/\D/g, "").length !== 6) {
      setError(L("Veuillez saisir votre e-mail et le code à 6 chiffres.", "Please enter your email and 6-digit code."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/validate-reset-token`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: resetEmail.trim().toLowerCase(), code: resetCode.trim() }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data?.valid) {
        setTokenValidated(false);
        setError(data?.error || L("Code de réinitialisation invalide ou expiré.", "Invalid or expired reset code."));
        return;
      }
      setTokenValidated(true);
      setSuccess(L("Code validé. Choisissez maintenant votre nouveau mot de passe.", "Code verified. You can now set your new password."));
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setLoading(false);
    }
  };

  const handleResetSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    if (!resetEmail.trim() || resetCode.replace(/\D/g, "").length !== 6) {
      setError(L("Veuillez indiquer votre e-mail et le code à 6 chiffres.", "Please enter your email and 6-digit code."));
      return;
    }
    if (newPassword.length < 8 || !/[A-Za-z]/.test(newPassword) || !/\d/.test(newPassword)) {
      setError(L("Le nouveau mot de passe doit contenir au moins 8 caractères avec lettres et chiffres.", "New password must be at least 8 characters with letters and numbers."));
      return;
    }
    if (newPassword !== confirmNewPassword) {
      setError(L("Les deux mots de passe ne correspondent pas.", "Passwords do not match."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/reset-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: resetEmail.trim().toLowerCase(),
          code: resetCode.trim(),
          password: newPassword,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.error || L("Code invalide ou expiré.", "Invalid or expired code."));
        return;
      }
      setSuccess(L("Mot de passe réinitialisé avec succès ! Redirection vers la connexion...", "Password reset successfully! Redirecting to login..."));
      setTimeout(() => {
        navigate("/client/login", {
          replace: true,
          state: { notice: L("Votre mot de passe a été réinitialisé. Connectez-vous maintenant.", "Your password has been reset. You can now sign in.") },
        });
      }, 1200);
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setLoading(false);
    }
  };

  // ── 7. CHANGE PASSWORD (AUTHENTICATED) ─────────────────────────────────────
  const handleChangePasswordSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setSuccess("");
    if (!currentPassword || !changeNewPassword) {
      setError(L("Tous les champs sont requis.", "All fields are required."));
      return;
    }
    if (changeNewPassword.length < 8 || !/[A-Za-z]/.test(changeNewPassword) || !/\d/.test(changeNewPassword)) {
      setError(L("Le nouveau mot de passe doit contenir au moins 8 caractères avec lettres et chiffres.", "New password must be at least 8 characters with letters and numbers."));
      return;
    }
    if (changeNewPassword !== changeConfirmPassword) {
      setError(L("Les nouveaux mots de passe ne correspondent pas.", "New passwords do not match."));
      return;
    }
    const token = getClientSessionToken();
    if (!token) {
      setError(L("Session expirée. Veuillez vous reconnecter.", "Session expired. Please sign in again."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/change-password`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({
          currentPassword,
          newPassword: changeNewPassword,
          confirmPassword: changeConfirmPassword,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.error || L("Impossible de modifier le mot de passe.", "Could not change password."));
        return;
      }
      setCurrentPassword("");
      setChangeNewPassword("");
      setChangeConfirmPassword("");
      setSuccess(L("Votre mot de passe a été modifié avec succès. Un e-mail de confirmation a été envoyé.", "Your password has been updated. A confirmation email has been sent."));
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setLoading(false);
    }
  };

  // ── RENDER ─────────────────────────────────────────────────────────────────
  return (
    <AuthLayout>
      {(mode === "login" || mode === "register") && (
        <div className="account-auth-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={mode === "login"}
            className={`account-auth-tab${mode === "login" ? " is-active" : ""}`}
            onClick={() => navigate("/client/login")}
          >
            {L("Connexion", "Sign In")}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "register"}
            className={`account-auth-tab${mode === "register" ? " is-active" : ""}`}
            onClick={() => navigate("/client/register")}
          >
            {L("Créer un compte", "Create Account")}
          </button>
        </div>
      )}

      <AuthErrorMessage message={error} />
      <AuthSuccessMessage message={success} />

      {/* SCREEN 1: LOGIN */}
      {mode === "login" && (
        <AuthCard
          title={L("Connexion Client VIP", "VIP Client Sign In")}
          subtitle={L("Accédez à vos réservations, véhicules VIP, factures et conciergerie.", "Access your reservations, VIP vehicles, invoices and concierge.")}
        >
          <form onSubmit={handleLoginSubmit} noValidate>
            <div className="account-form-group">
              <label className="account-form-label" htmlFor="login-identifier">
                {L("Adresse e-mail ou téléphone", "Email address or phone")}
              </label>
              <input
                id="login-identifier"
                type="text"
                className="account-form-input"
                value={identifier}
                onChange={(e) => setIdentifier(e.target.value)}
                placeholder="nom@exemple.com"
                autoComplete="username"
                required
              />
            </div>

            <PasswordInput
              id="login-password"
              label={L("Mot de passe", "Password")}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password"
              showLabel={L("Afficher le mot de passe", "Show password")}
              hideLabel={L("Masquer le mot de passe", "Hide password")}
            />

            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "1.6rem", fontSize: "1.32rem" }}>
              <label style={{ display: "inline-flex", alignItems: "center", gap: "0.7rem", cursor: "pointer", color: "#344054" }}>
                <input
                  type="checkbox"
                  checked={rememberMe}
                  onChange={(e) => setRememberMe(e.target.checked)}
                />
                <span>{L("Se souvenir de moi", "Remember me")}</span>
              </label>
              <Link to="/client/forgot-password" style={{ color: "#D62828", fontWeight: 600 }}>
                {L("Mot de passe oublié ?", "Forgot password?")}
              </Link>
            </div>

            <button type="submit" className="account-btn-primary" disabled={loading}>
              {loading ? <AuthLoadingState label={L("Connexion...", "Signing in...")} /> : L("Se connecter", "Sign In")}
            </button>
          </form>

          <div className="auth3m-divider">{L("ou continuer avec", "or continue with")}</div>

          <button type="button" className="auth3m-btn-google" onClick={handleGoogleAuth} disabled={googleBusy}>
            {googleBusy ? (
              <AuthLoadingState label={L("Connexion Google...", "Connecting Google...")} dark />
            ) : (
              <>
                <i className="fa-brands fa-google" style={{ color: "#EA4335" }} aria-hidden="true" />
                <span>{L("Continuer avec Google", "Continue with Google")}</span>
              </>
            )}
          </button>

          <p style={{ marginTop: "1.8rem", fontSize: "1.35rem", color: "#475467", textAlign: "center" }}>
            {L("Pas encore de compte ?", "Don't have an account?")}{" "}
            <Link to="/client/register" style={{ color: "#D62828", fontWeight: 700 }}>
              {L("Créer un compte VIP", "Create a VIP account")}
            </Link>
          </p>
        </AuthCard>
      )}

      {/* SCREEN 2: REGISTRATION */}
      {mode === "register" && (
        <AuthCard
          title={L("Créer un compte VIP", "Create a VIP Account")}
          subtitle={L("Inscrivez-vous en quelques secondes et validez votre adresse e-mail par OTP.", "Sign up in seconds and verify your email address with OTP.")}
        >
          <form onSubmit={handleRegisterSubmit} noValidate>
            <div className="account-form-group">
              <label className="account-form-label" htmlFor="reg-name">{L("Nom complet", "Full name")}</label>
              <input
                id="reg-name"
                type="text"
                className="account-form-input"
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                placeholder={L("Ex: Jean-Paul Mbarga", "e.g. Jean-Paul Mbarga")}
                autoComplete="name"
                required
              />
            </div>

            <div className="account-form-group">
              <label className="account-form-label" htmlFor="reg-email">{L("Adresse e-mail", "Email address")}</label>
              <input
                id="reg-email"
                type="email"
                className="account-form-input"
                value={regEmail}
                onChange={(e) => setRegEmail(e.target.value)}
                placeholder="nom@exemple.com"
                autoComplete="email"
                required
              />
            </div>

            <div className="account-form-group">
              <label className="account-form-label" htmlFor="reg-phone">{L("Numéro de téléphone", "Phone number")}</label>
              <input
                id="reg-phone"
                type="tel"
                className="account-form-input"
                value={regPhone}
                onChange={(e) => setRegPhone(e.target.value)}
                placeholder="+237 6XX XX XX XX"
                autoComplete="tel"
                required
              />
            </div>

            <PasswordInput
              id="reg-password"
              label={L("Mot de passe", "Password")}
              value={regPassword}
              onChange={(e) => setRegPassword(e.target.value)}
              autoComplete="new-password"
              showLabel={L("Afficher le mot de passe", "Show password")}
              hideLabel={L("Masquer le mot de passe", "Hide password")}
            />
            <PasswordStrengthIndicator password={regPassword} isFr={isFr} />

            <div style={{ marginTop: "1.4rem" }}>
              <PasswordInput
                id="reg-confirm"
                label={L("Confirmer le mot de passe", "Confirm password")}
                value={regConfirm}
                onChange={(e) => setRegConfirm(e.target.value)}
                autoComplete="new-password"
                showLabel={L("Afficher le mot de passe", "Show password")}
                hideLabel={L("Masquer le mot de passe", "Hide password")}
              />
            </div>

            <label style={{ display: "flex", alignItems: "flex-start", gap: "0.9rem", fontSize: "1.3rem", color: "#344054", margin: "1.2rem 0 1.8rem", cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={termsAccepted}
                onChange={(e) => setTermsAccepted(e.target.checked)}
                style={{ marginTop: "0.3rem" }}
              />
              <span>
                {L(
                  "J'accepte les conditions générales d'utilisation et la politique de confidentialité de 3M SERVICES.",
                  "I accept the 3M SERVICES Terms & Conditions and Privacy Policy."
                )}
              </span>
            </label>

            <button type="submit" className="account-btn-primary" disabled={loading}>
              {loading ? <AuthLoadingState label={L("Création du compte...", "Creating account...")} /> : L("Créer mon compte VIP", "Create VIP Account")}
            </button>
          </form>

          <p style={{ marginTop: "1.6rem", fontSize: "1.35rem", color: "#475467", textAlign: "center" }}>
            {L("Déjà inscrit ?", "Already have an account?")}{" "}
            <Link to="/client/login" style={{ color: "#D62828", fontWeight: 700 }}>
              {L("Se connecter", "Sign In")}
            </Link>
          </p>
        </AuthCard>
      )}

      {/* SCREEN 3: EMAIL VERIFICATION (6-DIGIT OTP) */}
      {mode === "verify" && (
        <AuthCard
          title={L("Vérification de votre e-mail", "Verify Your Email")}
          subtitle={
            verifyEmail
              ? L(`Saisissez le code à 6 chiffres envoyé à ${verifyEmail}.`, `Enter the 6-digit code sent to ${verifyEmail}.`)
              : L("Saisissez votre adresse e-mail et votre code de vérification à 6 chiffres.", "Enter your email address and 6-digit verification code.")
          }
          badge={<EmailVerificationStatus verified={Boolean(existingClient?.emailVerified)} isFr={isFr} />}
        >
          {!editingEmail ? (
            <>
              <form onSubmit={handleVerifyEmail}>
                {!verifyEmail && (
                  <div className="account-form-group">
                    <label className="account-form-label" htmlFor="verify-email-input">
                      {L("Adresse e-mail", "Email address")}
                    </label>
                    <input
                      id="verify-email-input"
                      type="email"
                      className="account-form-input"
                      value={verifyEmail}
                      onChange={(e) => setVerifyEmail(e.target.value)}
                      required
                    />
                  </div>
                )}

                <OTPInput
                  value={verifyCode}
                  onChange={setVerifyCode}
                  disabled={loading}
                  ariaLabel={L("Code de vérification à 6 chiffres", "6-digit verification code")}
                />

                <button type="submit" className="account-btn-primary" disabled={loading || verifyCode.length !== 6}>
                  {loading ? <AuthLoadingState label={L("Vérification...", "Verifying...")} /> : L("Valider mon adresse e-mail", "Verify Email Address")}
                </button>
              </form>

              <ResendCountdown
                secondsLeft={countdown}
                setSecondsLeft={setCountdown}
                onResend={handleResendOtp}
                busy={resendBusy}
                isFr={isFr}
              />

              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: "1.6rem", paddingTop: "1.4rem", borderTop: "1px solid #e4e7ec", fontSize: "1.3rem" }}>
                <button
                  type="button"
                  className="auth3m-link-btn"
                  onClick={() => {
                    setEditingEmail(true);
                    setNewEmailInput(verifyEmail);
                    setError("");
                  }}
                >
                  {L("Modifier l'adresse e-mail", "Change email address")}
                </button>
                <Link to="/account/dashboard" style={{ color: "#475467", fontWeight: 600 }}>
                  {L("Continuer vers mon espace →", "Continue to dashboard →")}
                </Link>
              </div>
            </>
          ) : (
            <form onSubmit={handleChangeEmailSubmit}>
              <div className="account-form-group">
                <label className="account-form-label" htmlFor="new-email-input">
                  {L("Nouvelle adresse e-mail", "New email address")}
                </label>
                <input
                  id="new-email-input"
                  type="email"
                  className="account-form-input"
                  value={newEmailInput}
                  onChange={(e) => setNewEmailInput(e.target.value)}
                  placeholder="nouvelle@adresse.com"
                  required
                />
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "1rem" }}>
                <button type="button" className="auth3m-btn-secondary" onClick={() => setEditingEmail(false)}>
                  {L("Annuler", "Cancel")}
                </button>
                <button type="submit" className="account-btn-primary" style={{ marginTop: 0 }} disabled={loading}>
                  {loading ? <AuthLoadingState label={L("Envoi...", "Sending...")} /> : L("Mettre à jour & envoyer OTP", "Update & Send OTP")}
                </button>
              </div>
            </form>
          )}
        </AuthCard>
      )}

      {/* SCREEN 4: FORGOT PASSWORD */}
      {mode === "forgot" && (
        <AuthCard
          title={L("Mot de passe oublié", "Forgot Password")}
          subtitle={L("Saisissez votre adresse e-mail. Nous vous enverrons un code sécurisé pour réinitialiser votre mot de passe.", "Enter your email address. We will send you a secure code to reset your password.")}
        >
          <form onSubmit={handleForgotSubmit} noValidate>
            <div className="account-form-group">
              <label className="account-form-label" htmlFor="forgot-email">
                {L("Adresse e-mail", "Email address")}
              </label>
              <input
                id="forgot-email"
                type="email"
                className="account-form-input"
                value={forgotEmail}
                onChange={(e) => setForgotEmail(e.target.value)}
                placeholder="nom@exemple.com"
                autoComplete="email"
                required
              />
            </div>

            <button type="submit" className="account-btn-primary" disabled={loading}>
              {loading ? <AuthLoadingState label={L("Envoi en cours...", "Sending...")} /> : L("Envoyer le code de réinitialisation", "Send Reset Code")}
            </button>
          </form>

          <div style={{ display: "flex", justifyContent: "space-between", marginTop: "1.8rem", fontSize: "1.32rem" }}>
            <Link to="/client/login" style={{ color: "#475467", fontWeight: 600 }}>
              ← {L("Retour à la connexion", "Back to Sign In")}
            </Link>
            <Link to="/client/reset-password" style={{ color: "#D62828", fontWeight: 600 }}>
              {L("J'ai déjà un code →", "I already have a code →")}
            </Link>
          </div>
        </AuthCard>
      )}

      {/* SCREEN 5: RESET PASSWORD */}
      {mode === "reset" && (
        <AuthCard
          title={L("Réinitialiser le mot de passe", "Reset Password")}
          subtitle={L("Validez le code à 6 chiffres reçu par e-mail puis choisissez votre nouveau mot de passe.", "Verify the 6-digit code sent to your email, then choose your new password.")}
        >
          <form onSubmit={handleResetSubmit} noValidate>
            <div className="account-form-group">
              <label className="account-form-label" htmlFor="reset-email">
                {L("Adresse e-mail", "Email address")}
              </label>
              <input
                id="reset-email"
                type="email"
                className="account-form-input"
                value={resetEmail}
                onChange={(e) => {
                  setResetEmail(e.target.value);
                  setTokenValidated(false);
                }}
                placeholder="nom@exemple.com"
                required
              />
            </div>

            <label className="account-form-label">{L("Code de réinitialisation à 6 chiffres", "6-digit reset code")}</label>
            <OTPInput
              value={resetCode}
              onChange={(val) => {
                setResetCode(val);
                setTokenValidated(false);
              }}
              disabled={loading}
              ariaLabel={L("Code de réinitialisation à 6 chiffres", "6-digit reset code")}
            />

            {!tokenValidated && (
              <button
                type="button"
                className="auth3m-btn-secondary"
                style={{ marginBottom: "1.6rem" }}
                disabled={loading || resetCode.length !== 6}
                onClick={handleValidateResetToken}
              >
                {loading ? <AuthLoadingState label={L("Validation...", "Checking...")} dark /> : L("Vérifier le code", "Verify Reset Code")}
              </button>
            )}

            <PasswordInput
              id="reset-new-password"
              label={L("Nouveau mot de passe", "New password")}
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
              autoComplete="new-password"
              showLabel={L("Afficher", "Show")}
              hideLabel={L("Masquer", "Hide")}
            />
            <PasswordStrengthIndicator password={newPassword} isFr={isFr} />

            <div style={{ marginTop: "1.4rem" }}>
              <PasswordInput
                id="reset-confirm-password"
                label={L("Confirmer le nouveau mot de passe", "Confirm new password")}
                value={confirmNewPassword}
                onChange={(e) => setConfirmNewPassword(e.target.value)}
                autoComplete="new-password"
                showLabel={L("Afficher", "Show")}
                hideLabel={L("Masquer", "Hide")}
              />
            </div>

            <button type="submit" className="account-btn-primary" disabled={loading}>
              {loading ? <AuthLoadingState label={L("Mise à jour...", "Updating...")} /> : L("Confirmer le nouveau mot de passe", "Confirm New Password")}
            </button>
          </form>

          <p style={{ marginTop: "1.6rem", fontSize: "1.32rem", textAlign: "center" }}>
            <Link to="/client/login" style={{ color: "#475467", fontWeight: 600 }}>
              ← {L("Retour à la connexion", "Back to Sign In")}
            </Link>
          </p>
        </AuthCard>
      )}

      {/* SCREEN 6: CHANGE PASSWORD (AUTHENTICATED) */}
      {mode === "change-password" && (
        <AuthCard
          title={L("Changer mon mot de passe", "Change Password")}
          subtitle={L("Sécurisez votre compte client VIP. Toutes vos autres sessions seront automatiquement déconnectées.", "Secure your VIP client account. All other active sessions will be signed out automatically.")}
        >
          <form onSubmit={handleChangePasswordSubmit} noValidate>
            <PasswordInput
              id="cp-current"
              label={L("Mot de passe actuel", "Current password")}
              value={currentPassword}
              onChange={(e) => setCurrentPassword(e.target.value)}
              autoComplete="current-password"
              showLabel={L("Afficher", "Show")}
              hideLabel={L("Masquer", "Hide")}
            />

            <PasswordInput
              id="cp-new"
              label={L("Nouveau mot de passe", "New password")}
              value={changeNewPassword}
              onChange={(e) => setChangeNewPassword(e.target.value)}
              autoComplete="new-password"
              showLabel={L("Afficher", "Show")}
              hideLabel={L("Masquer", "Hide")}
            />
            <PasswordStrengthIndicator password={changeNewPassword} isFr={isFr} />

            <div style={{ marginTop: "1.4rem" }}>
              <PasswordInput
                id="cp-confirm"
                label={L("Confirmer le nouveau mot de passe", "Confirm new password")}
                value={changeConfirmPassword}
                onChange={(e) => setChangeConfirmPassword(e.target.value)}
                autoComplete="new-password"
                showLabel={L("Afficher", "Show")}
                hideLabel={L("Masquer", "Hide")}
              />
            </div>

            <button type="submit" className="account-btn-primary" disabled={loading}>
              {loading ? <AuthLoadingState label={L("Enregistrement...", "Saving...")} /> : L("Mettre à jour le mot de passe", "Update Password")}
            </button>
          </form>

          <p style={{ marginTop: "1.6rem", fontSize: "1.32rem", textAlign: "center" }}>
            <Link to="/account/dashboard" style={{ color: "#475467", fontWeight: 600 }}>
              ← {L("Retour à mon espace client", "Back to my dashboard")}
            </Link>
          </p>
        </AuthCard>
      )}
    </AuthLayout>
  );
}

export default ClientAuthPage;
