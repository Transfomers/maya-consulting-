import "./dist/styles.css";
import "./styles/Animations.css";
import { useEffect } from "react";
import { Route, Routes } from "react-router-dom";
import About from "./Pages/About";
import Home from "./Pages/Home";
import Navbar from "./components/Navbar";
import Models from "./Pages/Models";
import TestimonialsPage from "./Pages/TestimonialsPage";
import Team from "./Pages/Team";
import Contact from "./Pages/Contact";
import ApartmentsPage from "./Pages/ApartmentsPage";
import PwaInstallPrompt from "./components/PwaInstallPrompt";
import ScrollReveal from "./components/ScrollReveal";
import ScrollToTop from "./components/ScrollToTop";
import ClientPortalModal from "./components/ClientPortalModal";
import PrivateChatWidget from "./components/PrivateChatWidget";
import ReservationCompletionPopup from "./components/ReservationCompletionPopup";
import ClientPromoPopup from "./components/ClientPromoPopup";
import VisitorLocation from "./components/VisitorLocation";
import { LanguageProvider } from "./context/LanguageContext";
import { startPendingContactsSync } from "./utils/pendingContacts";
import installFrenchFormMessages from "./utils/formMessages";
import "./styles/Forms.css";
import ChatPage from "./Pages/ChatPage";
import AccountPage from "./Pages/AccountPage";
import ClientAuthPage from "./Pages/ClientAuthPage";
import InstallPage from "./Pages/InstallPage";
import { initNotificationAudioUnlock } from "./utils/notificationSound";
import { restoreClientSession, getCurrentClient } from "./utils/customerAccounts";
import { recognizeVisitor, linkVisitorToAuthenticatedAccount } from "./utils/visitorRecognition";
import "./styles/Responsive.css"; // correctifs mobile, chargé en dernier

installFrenchFormMessages();

// URL de l'admin Flask : REACT_APP_ADMIN_URL au build, sinon port 5002 en local.
const ADMIN_ORIGIN =
  process.env.REACT_APP_ADMIN_URL ||
  (["localhost", "127.0.0.1"].includes(window.location.hostname)
    ? "http://127.0.0.1:5002"
    : "");

const AdminRedirect = () => {
  const path = window.location.pathname + window.location.search;
  if (ADMIN_ORIGIN) {
    const base = ADMIN_ORIGIN.replace(/\/admin\/dashboard\/?$/, "").replace(/\/$/, "");
    window.location.replace(`${base}${path.startsWith("/admin") ? path : "/admin/login"}`);
    return null;
  }
  window.location.replace(path.startsWith("/admin") ? path : "/admin/login");
  return null;
};

function App() {
  // Renvoie automatiquement les messages de contact restés en attente (connexion coupée)
  useEffect(() => {
    initNotificationAudioUnlock();
    restoreClientSession();
    recognizeVisitor(window.location.pathname).then(() => {
      const activeAcct = getCurrentClient();
      if (activeAcct && (activeAcct.accountNumber || activeAcct.id)) {
        linkVisitorToAuthenticatedAccount(activeAcct);
      }
    });
    const onAuthChanged = () => {
      const activeAcct = getCurrentClient();
      if (activeAcct && (activeAcct.accountNumber || activeAcct.id)) {
        linkVisitorToAuthenticatedAccount(activeAcct);
      }
    };
    window.addEventListener("3m-client-auth-changed", onAuthChanged);
    const stopSync = startPendingContactsSync();
    return () => {
      window.removeEventListener("3m-client-auth-changed", onAuthChanged);
      if (typeof stopSync === "function") stopSync();
    };
  }, []);

  return (
    <LanguageProvider>
      <ScrollToTop />
      <ScrollReveal />
      <PwaInstallPrompt />
      <Navbar />
      <ClientPortalModal />
      <PrivateChatWidget />
      <ReservationCompletionPopup />
      <ClientPromoPopup />
      <VisitorLocation />
      <Routes>
        <Route index path="/" element={<Home />} />
        <Route path="about" element={<About />} />
        <Route path="models" element={<Models />} />
        <Route path="apartments" element={<ApartmentsPage />} />
        <Route path="appartements" element={<ApartmentsPage />} />
        <Route path="appartement" element={<ApartmentsPage />} />
        <Route path="appartements-meubles" element={<ApartmentsPage />} />
        <Route path="appartement-meuble-yaounde" element={<ApartmentsPage />} />
        <Route path="testimonials" element={<TestimonialsPage />} />
        <Route path="team" element={<Team />} />
        <Route path="contact" element={<Contact />} />
        <Route path="chat" element={<ChatPage />} />
        <Route path="messages" element={<ChatPage />} />
        <Route path="client/login" element={<ClientAuthPage mode="login" />} />
        <Route path="client/register" element={<ClientAuthPage mode="register" />} />
        <Route path="client/verify-email" element={<ClientAuthPage mode="verify" />} />
        <Route path="client/forgot-password" element={<ClientAuthPage mode="forgot" />} />
        <Route path="client/reset-password" element={<ClientAuthPage mode="reset" />} />
        <Route path="client/change-password" element={<ClientAuthPage mode="change-password" />} />
        <Route path="account" element={<AccountPage />} />
        <Route path="account/:tab" element={<AccountPage />} />
        <Route path="install" element={<InstallPage />} />
        <Route path="app-install" element={<InstallPage />} />
        {/* Admin routes forward strictly to the dedicated Flask Admin Portal */}
        <Route path="admin" element={<AdminRedirect />} />
        <Route path="admin/*" element={<AdminRedirect />} />
      </Routes>
    </LanguageProvider>
  );
}

export default App;
