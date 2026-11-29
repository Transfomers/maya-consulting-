import React, { useState, useEffect } from "react";
import { Link, useNavigate } from "react-router-dom";
import Footer from "../components/Footer";
import { useTranslation } from "../context/LanguageContext";
import { API_BASE } from "../config/api";
import { googleLogin } from "../firebase";
import {
  getCurrentClient,
  setCurrentClient,
  setClientSessionToken,
  stripSensitiveClientFields
} from "../utils/customerAccounts";
import "../styles/AuthPage.css";

/**
 * Dedicated Client Portal Authentication Pages:
 *   /client/login
 *   /client/register
 *   /client/forgot-password
 */
function ClientAuthPage({ mode = "login" }) {
  const { lang } = useTranslation();
  const isFr = lang === "fr";
  const L = (fr, en) => (isFr ? fr : en);
  const navigate = useNavigate();

  // Login state
  const [identifier, setIdentifier] = useState("");
  const [password, setPassword] = useState("");
  const [rememberMe, setRememberMe] = useState(true);
  const [showPw, setShowPw] = useState(false);

  // Register state
  const [fullName, setFullName] = useState("");
  const [regEmail, setRegEmail] = useState("");
  const [regPhone, setRegPhone] = useState("");
  const [regPassword, setRegPassword] = useState("");
  const [regConfirm, setRegConfirm] = useState("");
  const [termsAccepted, setTermsAccepted] = useState(false);

  // Email verification step after register
  const [verifyEmail, setVerifyEmail] = useState("");
  const [verifyCode, setVerifyCode] = useState("");

  // Forgot / Reset password state
  const [forgotEmail, setForgotEmail] = useState("");
  const [resetStep, setResetStep] = useState(false);
  const [resetCode, setResetCode] = useState("");
  const [newPassword, setNewPassword] = useState("");

  const [loading, setLoading] = useState(false);
  const [googleBusy, setGoogleBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setError("");
    setNotice("");
    const existing = getCurrentClient();
    if (existing && mode !== "forgot" && !verifyEmail) {
      navigate("/account/dashboard", { replace: true });
    }
  }, [mode, navigate, verifyEmail]);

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

  const handleLoginSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setNotice("");
    if (!identifier.trim() || !password) {
      setError(L("Veuillez saisir votre identifiant et votre mot de passe.", "Please enter your email/phone and password."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ identifier: identifier.trim(), password, rememberMe })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data?.client) {
        setError(data?.error || L("Identifiant ou mot de passe incorrect.", "Invalid credentials."));
        return;
      }
      finishClientSession(data, rememberMe);
      navigate("/account/dashboard", { replace: true });
    } catch (_) {
      setError(L("Erreur réseau. Veuillez réessayer.", "Network error. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  const handleRegisterSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setNotice("");
    if (fullName.trim().length < 2) {
      setError(L("Veuillez indiquer votre nom complet.", "Please enter your full name."));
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
      setError(L("Le mot de passe doit contenir au moins 8 caractères avec lettres et chiffres.", "Password must be at least 8 characters with letters and numbers."));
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
          language: lang
        })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data?.client) {
        setError(data?.error || L("Impossible de créer le compte.", "Could not create account."));
        return;
      }
      finishClientSession(data, rememberMe);
      if (data.emailVerificationRequired) {
        setVerifyEmail(data.client.email);
        setNotice(L("Compte créé ! Saisissez votre code de vérification e-mail ou continuez vers votre espace client.", "Account created! Enter your email verification code or continue to your dashboard."));
      } else {
        navigate("/account/dashboard", { replace: true });
      }
    } catch (_) {
      setError(L("Erreur réseau. Veuillez réessayer.", "Network error. Please try again."));
    } finally {
      setLoading(false);
    }
  };

  const handleVerifyEmail = async (e) => {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/verify-email`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: verifyEmail, code: verifyCode.trim() })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.error || L("Code invalide.", "Invalid code."));
        return;
      }
      if (data.client) setCurrentClient(stripSensitiveClientFields(data.client));
      navigate("/account/dashboard", { replace: true });
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setLoading(false);
    }
  };

  const handleGoogleAuth = async () => {
    setError("");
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
          language: lang
        })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data?.client) {
        setError(data?.error || L("La connexion Google a échoué.", "Google sign-in failed."));
        return;
      }
      data.client = {
        ...data.client,
        email: data.client.email || gEmail,
        googleEmail: data.client.googleEmail || gEmail,
        provider: "google"
      };
      finishClientSession(data, true);
      navigate("/account/dashboard", { replace: true });
    } catch (err) {
      if (err?.code !== "auth/popup-closed-by-user") {
        setError(L("Connexion Google indisponible. Utilisez votre e-mail et mot de passe.", "Google sign-in failed. Please use email and password."));
      }
    } finally {
      setGoogleBusy(false);
    }
  };

  const handleForgotSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setNotice("");
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(forgotEmail.trim())) {
      setError(L("Veuillez saisir une adresse e-mail valide.", "Please enter a valid email address."));
      return;
    }
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/forgot-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: forgotEmail.trim().toLowerCase() })
      });
      const data = await res.json().catch(() => ({}));
      setNotice(data?.message || L("Si un compte existe, un code de réinitialisation a été envoyé.", "If an account exists, a reset code has been sent."));
      setResetStep(true);
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setLoading(false);
    }
  };

  const handleResetSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setNotice("");
    setLoading(true);
    try {
      const res = await fetch(`${API_BASE}/client/auth/reset-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: forgotEmail.trim().toLowerCase(),
          code: resetCode.trim(),
          password: newPassword
        })
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(data?.error || L("Impossible de réinitialiser le mot de passe.", "Could not reset password."));
        return;
      }
      setNotice(L("Mot de passe réinitialisé ! Vous pouvez maintenant vous connecter.", "Password reset! You can now sign in."));
      setTimeout(() => navigate("/client/login"), 1200);
    } catch (_) {
      setError(L("Erreur réseau.", "Network error."));
    } finally {
      setLoading(false);
    }
  };

  return (
    <>
      <div className="account-page">
        <div className="account-container">
          <div className="auth3m">
            {/* Customer-facing welcoming visual panel */}
            <aside className="auth3m-visual" style={{ backgroundImage: "url(/images/cars/toyota-landcruiser-v8-black.webp)" }}>
              <span className="auth3m-tag">
                <i className="fa-solid fa-crown"></i> {L("Espace Client 3M SERVICES", "3M SERVICES Client Portal")}
              </span>
              <div>
                <h2>
                  {mode === "register"
                    ? L("Rejoignez le Club Client 3M SERVICES", "Join the 3M SERVICES Client Club")
                    : mode === "forgot"
                    ? L("Récupération sécurisée de votre compte", "Secure Account Recovery")
                    : L("Vos réservations, au même endroit", "All your bookings in one place")}
                </h2>
                <ul>
                  <li><i className="fa-solid fa-calendar-check"></i> {L("Suivez et modifiez vos réservations", "Track & modify your bookings")}</li>
                  <li><i className="fa-solid fa-comments"></i> {L("Chat privé 24/7 avec notre conciergerie", "24/7 private concierge chat")}</li>
                  <li><i className="fa-solid fa-heart"></i> {L("Retrouvez vos véhicules favoris", "Keep your favourite vehicles")}</li>
                </ul>
              </div>
            </aside>

            <div className="account-auth-shell">
              {verifyEmail ? (
                <>
                  <h1 className="account-auth-title">{L("Vérifiez votre e-mail", "Verify Your Email")}</h1>
                  <p className="account-auth-subtitle">
                    {L(`Un code à 6 chiffres a été généré pour ${verifyEmail}.`, `A 6-digit verification code was issued for ${verifyEmail}.`)}
                  </p>
                  {notice && <div className="account-alert-success" role="status">{notice}</div>}
                  {error && <div className="account-alert-error" role="alert">{error}</div>}
                  <form className="account-form-stack" onSubmit={handleVerifyEmail}>
                    <div className="account-field">
                      <label>{L("Code de vérification (6 chiffres)", "Verification Code (6 digits)")}</label>
                      <input type="text" maxLength={6} value={verifyCode} onChange={(e) => setVerifyCode(e.target.value)} placeholder="123456" required />
                    </div>
                    <button type="submit" className="account-btn-primary" disabled={loading}>
                      {loading ? L("Vérification…", "Verifying…") : L("Vérifier mon e-mail", "Verify Email")}
                    </button>
                    <button type="button" className="account-btn-secondary" onClick={() => navigate("/account/dashboard")}>
                      {L("Continuer vers mon espace client", "Continue to Dashboard")}
                    </button>
                  </form>
                </>
              ) : mode === "login" ? (
                <>
                  <h1 className="account-auth-title">{L("Connexion Client", "Client Sign In")}</h1>
                  <p className="account-auth-subtitle">
                    {L("Accédez à vos réservations, favoris et discussions privées.", "Access your bookings, favorites, and private chat.")}
                  </p>

                  {notice && <div className="account-alert-success" role="status">{notice}</div>}
                  {error && <div className="account-alert-error" role="alert">{error}</div>}

                  <button type="button" className="google-auth-btn" onClick={handleGoogleAuth} disabled={googleBusy}>
                    <img src="/google.svg" alt="Google" />
                    <span>{googleBusy ? L("Connexion Google…", "Signing in…") : L("Continuer avec Google", "Continue with Google")}</span>
                  </button>

                  <div className="auth3m-divider"><span>{L("ou", "or")}</span></div>

                  <form className="account-form-stack" onSubmit={handleLoginSubmit} noValidate>
                    <div className="account-field">
                      <label htmlFor="cli-id">{L("Email, téléphone ou nom d'utilisateur", "Email, phone or username")}</label>
                      <input
                        id="cli-id"
                        type="text"
                        autoComplete="username"
                        value={identifier}
                        onChange={(e) => setIdentifier(e.target.value)}
                        placeholder={L("ex. jean@exemple.com ou +237 6XX...", "e.g. john@example.com")}
                        required
                      />
                    </div>
                    <div className="account-field">
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <label htmlFor="cli-pw">{L("Mot de passe", "Password")}</label>
                        <Link to="/client/forgot-password" style={{ fontSize: "1.25rem", color: "#E20713", fontWeight: 600 }}>
                          {L("Mot de passe oublié ?", "Forgot password?")}
                        </Link>
                      </div>
                      <div style={{ position: "relative" }}>
                        <input
                          id="cli-pw"
                          type={showPw ? "text" : "password"}
                          autoComplete="current-password"
                          value={password}
                          onChange={(e) => setPassword(e.target.value)}
                          placeholder="••••••••"
                          required
                        />
                        <button
                          type="button"
                          onClick={() => setShowPw((s) => !s)}
                          aria-label={L("Afficher le mot de passe", "Toggle password")}
                          style={{ position: "absolute", right: "1rem", top: "50%", transform: "translateY(-50%)", border: "none", background: "transparent", cursor: "pointer", color: "#64748b" }}
                        >
                          <i className={`fa-regular ${showPw ? "fa-eye-slash" : "fa-eye"}`}></i>
                        </button>
                      </div>
                    </div>

                    <label style={{ display: "flex", alignItems: "center", gap: "0.8rem", fontSize: "1.35rem", cursor: "pointer" }}>
                      <input type="checkbox" checked={rememberMe} onChange={(e) => setRememberMe(e.target.checked)} />
                      <span>{L("Se souvenir de moi (session persistante 30 jours)", "Remember me (30-day persistent session)")}</span>
                    </label>

                    <button type="submit" className="account-btn-primary" disabled={loading}>
                      {loading ? L("Connexion…", "Signing in…") : L("Se connecter", "Sign In")}
                    </button>
                  </form>

                  <p style={{ marginTop: "1.8rem", textAlign: "center", fontSize: "1.4rem" }}>
                    {L("Pas encore de compte ?", "New to 3M SERVICES?")}{" "}
                    <Link to="/client/register" style={{ color: "#E20713", fontWeight: 700 }}>
                      {L("Créer un compte client", "Create a client account")}
                    </Link>
                  </p>
                </>
              ) : mode === "register" ? (
                <>
                  <h1 className="account-auth-title">{L("Créer un Compte Client", "Create Client Account")}</h1>
                  <p className="account-auth-subtitle">
                    {L("Inscription rapide pour réserver et suivre vos véhicules 3M SERVICES.", "Quick registration to book and manage your 3M SERVICES vehicles.")}
                  </p>

                  {error && <div className="account-alert-error" role="alert">{error}</div>}

                  <button type="button" className="google-auth-btn" onClick={handleGoogleAuth} disabled={googleBusy}>
                    <img src="/google.svg" alt="Google" />
                    <span>{googleBusy ? L("Inscription Google…", "Signing up…") : L("S'inscrire avec Google", "Sign up with Google")}</span>
                  </button>

                  <div className="auth3m-divider"><span>{L("ou", "or")}</span></div>

                  <form className="account-form-stack" onSubmit={handleRegisterSubmit} noValidate>
                    <div className="account-field">
                      <label htmlFor="reg-name">{L("Nom complet", "Full Name")} *</label>
                      <input id="reg-name" type="text" autoComplete="name" value={fullName} onChange={(e) => setFullName(e.target.value)} placeholder={L("Ex. Jean-Paul Mballa", "e.g. John Doe")} required />
                    </div>
                    <div className="account-field">
                      <label htmlFor="reg-email">{L("Adresse e-mail", "Email Address")} *</label>
                      <input id="reg-email" type="email" autoComplete="email" value={regEmail} onChange={(e) => setRegEmail(e.target.value)} placeholder="vous@exemple.com" required />
                    </div>
                    <div className="account-field">
                      <label htmlFor="reg-phone">{L("Numéro de téléphone", "Phone Number")} *</label>
                      <input id="reg-phone" type="tel" autoComplete="tel" value={regPhone} onChange={(e) => setRegPhone(e.target.value)} placeholder="+237 6XX XX XX XX" required />
                    </div>
                    <div className="account-field">
                      <label htmlFor="reg-pw">{L("Mot de passe (8 car. min, lettres + chiffres)", "Password (min 8 chars, letters + numbers)")} *</label>
                      <input id="reg-pw" type="password" autoComplete="new-password" value={regPassword} onChange={(e) => setRegPassword(e.target.value)} placeholder="••••••••" required />
                    </div>
                    <div className="account-field">
                      <label htmlFor="reg-pw2">{L("Confirmer le mot de passe", "Confirm Password")} *</label>
                      <input id="reg-pw2" type="password" autoComplete="new-password" value={regConfirm} onChange={(e) => setRegConfirm(e.target.value)} placeholder="••••••••" required />
                    </div>

                    <label style={{ display: "flex", alignItems: "flex-start", gap: "0.8rem", fontSize: "1.3rem", cursor: "pointer" }}>
                      <input type="checkbox" checked={termsAccepted} onChange={(e) => setTermsAccepted(e.target.checked)} style={{ marginTop: "0.3rem" }} />
                      <span>{L("J'accepte les conditions générales d'utilisation et la politique de confidentialité de 3M SERVICES.", "I accept 3M SERVICES Terms & Conditions and Privacy Policy.")}</span>
                    </label>

                    <label style={{ display: "flex", alignItems: "center", gap: "0.8rem", fontSize: "1.3rem", cursor: "pointer" }}>
                      <input type="checkbox" checked={rememberMe} onChange={(e) => setRememberMe(e.target.checked)} />
                      <span>{L("Se souvenir de moi", "Remember me")}</span>
                    </label>

                    <button type="submit" className="account-btn-primary" disabled={loading}>
                      {loading ? L("Création…", "Creating…") : L("Créer mon compte", "Create Account")}
                    </button>
                  </form>

                  <p style={{ marginTop: "1.8rem", textAlign: "center", fontSize: "1.4rem" }}>
                    {L("Déjà inscrit ?", "Already have an account?")}{" "}
                    <Link to="/client/login" style={{ color: "#E20713", fontWeight: 700 }}>
                      {L("Se connecter", "Sign In")}
                    </Link>
                  </p>
                </>
              ) : (
                <>
                  <h1 className="account-auth-title">{L("Mot de passe oublié", "Forgot Password")}</h1>
                  <p className="account-auth-subtitle">
                    {L("Saisissez votre e-mail client pour recevoir un code de réinitialisation sécurisé.", "Enter your client email to receive a secure reset code.")}
                  </p>

                  {notice && <div className="account-alert-success" role="status">{notice}</div>}
                  {error && <div className="account-alert-error" role="alert">{error}</div>}

                  {!resetStep ? (
                    <form className="account-form-stack" onSubmit={handleForgotSubmit} noValidate>
                      <div className="account-field">
                        <label htmlFor="fp-email">{L("Adresse e-mail", "Email Address")} *</label>
                        <input id="fp-email" type="email" value={forgotEmail} onChange={(e) => setForgotEmail(e.target.value)} placeholder="vous@exemple.com" required />
                      </div>
                      <button type="submit" className="account-btn-primary" disabled={loading}>
                        {loading ? L("Envoi…", "Sending…") : L("Envoyer le code de réinitialisation", "Send Reset Code")}
                      </button>
                    </form>
                  ) : (
                    <form className="account-form-stack" onSubmit={handleResetSubmit} noValidate>
                      <div className="account-field">
                        <label htmlFor="rp-code">{L("Code reçu (6 chiffres)", "Reset Code (6 digits)")} *</label>
                        <input id="rp-code" type="text" maxLength={6} value={resetCode} onChange={(e) => setResetCode(e.target.value)} placeholder="123456" required />
                      </div>
                      <div className="account-field">
                        <label htmlFor="rp-pw">{L("Nouveau mot de passe", "New Password")} *</label>
                        <input id="rp-pw" type="password" value={newPassword} onChange={(e) => setNewPassword(e.target.value)} placeholder="••••••••" required />
                      </div>
                      <button type="submit" className="account-btn-primary" disabled={loading}>
                        {loading ? L("Mise à jour…", "Updating…") : L("Réinitialiser le mot de passe", "Reset Password")}
                      </button>
                    </form>
                  )}

                  <p style={{ marginTop: "1.8rem", textAlign: "center", fontSize: "1.4rem" }}>
                    <Link to="/client/login" style={{ color: "#E20713", fontWeight: 700 }}>
                      &larr; {L("Retour à la connexion client", "Back to Client Sign In")}
                    </Link>
                  </p>
                </>
              )}
            </div>
          </div>
        </div>
      </div>
      <Footer />
    </>
  );
}

export default ClientAuthPage;
