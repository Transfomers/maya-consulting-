import React from "react";
import Footer from "../Footer";
import { useTranslation } from "../../context/LanguageContext";
import "../../styles/AuthPage.css";
import "./AuthComponents.css";

/**
 * AuthLayout — Responsive branded split-panel layout for 3M SERVICES authentication screens.
 */
export default function AuthLayout({ children, badge, headline, highlights }) {
  const { lang } = useTranslation();
  const isFr = lang === "fr";

  const defaultBadge = badge || (isFr ? "Espace Client VIP · 3M SERVICES" : "VIP Client Portal · 3M SERVICES");
  const defaultHeadline =
    headline ||
    (isFr
      ? "Votre mobilité VIP & vos résidences de prestige au Cameroun"
      : "Your VIP mobility & prestige furnished residences in Cameroon");

  const defaultHighlights = highlights || [
    {
      icon: "fa-solid fa-car-side",
      text: isFr ? "SUV 4x4, berlines exécutives et chauffeurs dédiés 24/7" : "4x4 SUVs, executive sedans & 24/7 dedicated chauffeurs",
    },
    {
      icon: "fa-solid fa-shield-halved",
      text: isFr ? "Comptes sécurisés par vérification OTP e-mail" : "Accounts secured with email OTP verification",
    },
    {
      icon: "fa-solid fa-file-contract",
      text: isFr ? "Suivi en temps réel de vos réservations, contrats et factures" : "Real-time tracking of bookings, contracts & invoices",
    },
  ];

  return (
    <>
      <main className="auth3m-page">
        <div className="auth3m">
          <aside
            className="auth3m-visual"
            style={{
              backgroundImage: "url('/images/hero/hero-prado-vip.jpg')",
            }}
          >
            <span className="auth3m-tag">
              <i className="fa-solid fa-crown" aria-hidden="true" />
              {defaultBadge}
            </span>

            <div>
              <h2>{defaultHeadline}</h2>
              <ul>
                {defaultHighlights.map((item, idx) => (
                  <li key={idx}>
                    <i className={item.icon} aria-hidden="true" />
                    <span>{item.text}</span>
                  </li>
                ))}
              </ul>
            </div>
          </aside>

          <section className="account-auth-shell" aria-live="polite">
            {children}
          </section>
        </div>
      </main>
      <Footer />
    </>
  );
}
