import React, { useState, useEffect } from "react";
import { useLocation } from "react-router-dom";
import { useTranslation } from "../context/LanguageContext";
import "./GallerySection.css";

const GALLERY_VEHICLES = [
  {
    id: "range-rover",
    name: "Range Rover Prestige",
    cat: "suv",
    views: [
      { labelFr: "Face avant", labelEn: "Front view", src: "/images/cars/flotte/range-rover-front.webp" },
      { labelFr: "Vue studio", labelEn: "Studio angle", src: "/images/cars/flotte/range-rover-studio.webp" },
      { labelFr: "Intérieur cuir", labelEn: "Leather interior", src: "/images/cars/flotte/range-rover-interior.webp" },
      { labelFr: "Tableau de bord", labelEn: "Dashboard", src: "/images/cars/flotte/range-rover-dashboard.webp" }
    ]
  },
  {
    id: "prado-vip",
    name: "Toyota Land Cruiser Prado VIP",
    cat: "suv",
    views: [
      { labelFr: "Face avant VIP", labelEn: "Front view", src: "/images/cars/toyota-prado-txl-front.webp" },
      { labelFr: "Angle 4x4", labelEn: "4x4 angle", src: "/images/cars/flotte/prado-offroad-front.webp" },
      { labelFr: "Profil latéral", labelEn: "Side profile", src: "/images/cars/flotte/prado-side.webp" },
      { labelFr: "Face arrière", labelEn: "Rear view", src: "/images/cars/toyota-prado-rear.webp" }
    ]
  },
  {
    id: "berline-vip",
    name: "Berline Toyota Prestige",
    cat: "berline",
    views: [
      { labelFr: "Face avant HD", labelEn: "Front HD", src: "/images/cars/toyota-camry-front.webp" },
      { labelFr: "Angle avant", labelEn: "Front angle", src: "/images/cars/flotte/berline-front.webp" },
      { labelFr: "Face arrière", labelEn: "Rear view", src: "/images/cars/flotte/berline-rear.webp" },
      { labelFr: "Intérieur VIP", labelEn: "VIP interior", src: "/images/cars/flotte/berline-interior.webp" }
    ]
  },
  {
    id: "pickup-toyota",
    name: "Toyota Hilux Pick-up 4x4",
    cat: "pickup",
    views: [
      { labelFr: "Face avant", labelEn: "Front view", src: "/images/cars/flotte/pickup-toyota-front.webp" },
      { labelFr: "Profil latéral", labelEn: "Side profile", src: "/images/cars/flotte/pickup-toyota-side.webp" },
      { labelFr: "Face arrière", labelEn: "Rear view", src: "/images/cars/flotte/pickup-toyota-rear.webp" },
      { labelFr: "Intérieur", labelEn: "Interior", src: "/images/cars/flotte/pickup-toyota-interior.webp" },
      { labelFr: "Tableau de bord", labelEn: "Dashboard", src: "/images/cars/flotte/pickup-toyota-dashboard.webp" }
    ]
  },
  {
    id: "pickup-bleu",
    name: "Pick-up 4x4 Double Cabine",
    cat: "pickup",
    views: [
      { labelFr: "Face avant", labelEn: "Front view", src: "/images/cars/flotte/pickup-bleu-front.webp" },
      { labelFr: "Profil latéral", labelEn: "Side profile", src: "/images/cars/flotte/pickup-bleu-side.webp" },
      { labelFr: "Face arrière", labelEn: "Rear view", src: "/images/cars/flotte/pickup-bleu-rear.webp" },
      { labelFr: "Intérieur", labelEn: "Interior", src: "/images/cars/flotte/pickup-bleu-interior.webp" },
      { labelFr: "Tableau de bord", labelEn: "Dashboard", src: "/images/cars/flotte/pickup-bleu-dashboard.webp" }
    ]
  },
  {
    id: "lc79",
    name: "Toyota Land Cruiser 79",
    cat: "pickup",
    views: [
      { labelFr: "Face avant", labelEn: "Front view", src: "/images/cars/flotte/lc79-front.webp" },
      { labelFr: "Profil latéral", labelEn: "Side profile", src: "/images/cars/flotte/lc79-side.webp" },
      { labelFr: "Benne / Arrière", labelEn: "Cargo bed", src: "/images/cars/flotte/lc79-bed.webp" },
      { labelFr: "Intérieur", labelEn: "Interior", src: "/images/cars/flotte/lc79-interior.webp" }
    ]
  },
  {
    id: "hiace-vip",
    name: "Toyota Hiace VIP",
    cat: "suv",
    views: [
      { labelFr: "Face avant", labelEn: "Front view", src: "/images/cars/flotte/hiace-front.webp" },
      { labelFr: "Face arrière", labelEn: "Rear view", src: "/images/cars/flotte/hiace-rear.webp" }
    ]
  },
  {
    id: "landcruiser-v8",
    name: "Toyota Land Cruiser V8",
    cat: "suv",
    views: [
      { labelFr: "Vue principale HD", labelEn: "Main HD view", src: "/images/cars/toyota-landcruiser-v8-black.webp" },
      { labelFr: "Land Cruiser LC300", labelEn: "LC300 view", src: "/images/cars/toyota-lc300.webp" }
    ]
  }
];

function GallerySection() {
  const { lang } = useTranslation();
  const location = useLocation();
  const isFr = lang !== "en";
  const [filter, setFilter] = useState("all");
  const [activeAngles, setActiveAngles] = useState({});
  const [modalVehicle, setModalVehicle] = useState(null);
  const [modalViewIdx, setModalViewIdx] = useState(0);

  useEffect(() => {
    if (location.hash === "#galerie") {
      setTimeout(() => {
        document.getElementById("galerie")?.scrollIntoView({ behavior: "smooth" });
      }, 120);
    }
  }, [location.hash]);

  const visible = filter === "all" ? GALLERY_VEHICLES : GALLERY_VEHICLES.filter((v) => v.cat === filter);

  const openModal = (vehicle, idx = 0) => {
    setModalVehicle(vehicle);
    setModalViewIdx(idx);
  };

  const stepModal = (dir) => {
    if (!modalVehicle) return;
    const len = modalVehicle.views.length;
    setModalViewIdx((modalViewIdx + dir + len) % len);
  };

  return (
    <section id="galerie" className="m3-gallery-section">
      <div className="container">
        <div className="m3-gallery__head">
          <span className="m3-gallery__badge">
            <i className="fa-solid fa-camera"></i> {isFr ? "GALERIE PHOTOS — ANGLES & INTÉRIEURS" : "PHOTO GALLERY — ANGLES & INTERIORS"}
          </span>
          <h2 className="m3-gallery__title">
            {isFr ? "Galerie 3M SERVICES" : "3M SERVICES Gallery"}
          </h2>
          <p className="m3-gallery__sub">
            {isFr
              ? "Inspectez chaque véhicule de notre flotte sous tous ses angles (avant, profil, arrière, intérieur et tableau de bord)."
              : "Inspect every vehicle in our fleet from every angle (front, side, rear, interior, and dashboard)."}
          </p>

          <div className="m3-gallery__filters" role="tablist" aria-label={isFr ? "Catégories galerie" : "Gallery categories"}>
            {[
              { key: "all", fr: "Toute la flotte", en: "All fleet" },
              { key: "suv", fr: "SUV & 4x4 VIP", en: "VIP SUVs & 4x4" },
              { key: "berline", fr: "Berlines", en: "Sedans" },
              { key: "pickup", fr: "Pick-up & Utilitaires", en: "Pickups & Utility" }
            ].map((tab) => (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={filter === tab.key}
                className={`m3-gallery__tab ${filter === tab.key ? "is-active" : ""}`}
                onClick={() => setFilter(tab.key)}
              >
                {isFr ? tab.fr : tab.en}
              </button>
            ))}
          </div>
        </div>

        <div className="m3-gallery__vehicles-grid">
          {visible.map((v) => {
            const curIdx = activeAngles[v.id] || 0;
            const curView = v.views[curIdx] || v.views[0];
            return (
              <div key={v.id} className="m3-gallery__vcard">
                <button
                  type="button"
                  className="m3-gallery__vmedia"
                  onClick={() => openModal(v, curIdx)}
                  aria-label={`${v.name} — ${isFr ? curView.labelFr : curView.labelEn}`}
                >
                  <img src={curView.src} alt={`${v.name} — ${isFr ? curView.labelFr : curView.labelEn}`} loading="lazy" />
                  <span className="m3-gallery__vcount">
                    <i className="fa-solid fa-images"></i> {v.views.length} {isFr ? "vues" : "views"}
                  </span>
                  <span className="m3-gallery__vexpand"><i className="fa-solid fa-expand"></i></span>
                </button>

                <div className="m3-gallery__vbody">
                  <div className="m3-gallery__vtitle">{v.name}</div>
                  <div className="m3-gallery__vangle-pills">
                    {v.views.map((vw, idx) => (
                      <button
                        key={`${v.id}-${idx}`}
                        type="button"
                        className={`m3-gallery__vpill ${idx === curIdx ? "is-active" : ""}`}
                        onClick={() => setActiveAngles((prev) => ({ ...prev, [v.id]: idx }))}
                      >
                        {isFr ? vw.labelFr : vw.labelEn}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {modalVehicle && modalVehicle.views[modalViewIdx] && (
        <div className="m3-gallery__lightbox" role="dialog" aria-modal="true" onClick={() => setModalVehicle(null)}>
          <button type="button" className="m3-gallery__lb-close" onClick={() => setModalVehicle(null)} aria-label={isFr ? "Fermer" : "Close"}>
            &times;
          </button>
          {modalVehicle.views.length > 1 && (
            <button
              type="button"
              className="m3-gallery__lb-nav is-prev"
              onClick={(e) => { e.stopPropagation(); stepModal(-1); }}
              aria-label={isFr ? "Angle précédent" : "Previous angle"}
            >
              <i className="fa-solid fa-chevron-left"></i>
            </button>
          )}
          <div className="m3-gallery__lb-content" onClick={(e) => e.stopPropagation()}>
            <img
              src={modalVehicle.views[modalViewIdx].src}
              alt={`${modalVehicle.name} — ${isFr ? modalVehicle.views[modalViewIdx].labelFr : modalVehicle.views[modalViewIdx].labelEn}`}
            />
            <div className="m3-gallery__lb-caption">
              {modalVehicle.name} · {isFr ? modalVehicle.views[modalViewIdx].labelFr : modalVehicle.views[modalViewIdx].labelEn} ({modalViewIdx + 1} / {modalVehicle.views.length})
            </div>
            {modalVehicle.views.length > 1 && (
              <div className="m3-gallery__lb-thumbs">
                {modalVehicle.views.map((vw, idx) => (
                  <button
                    key={`lb-${idx}`}
                    type="button"
                    className={`m3-gallery__lb-thumb ${idx === modalViewIdx ? "is-active" : ""}`}
                    onClick={() => setModalViewIdx(idx)}
                  >
                    <img src={vw.src} alt={isFr ? vw.labelFr : vw.labelEn} />
                    <span>{isFr ? vw.labelFr : vw.labelEn}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
          {modalVehicle.views.length > 1 && (
            <button
              type="button"
              className="m3-gallery__lb-nav is-next"
              onClick={(e) => { e.stopPropagation(); stepModal(1); }}
              aria-label={isFr ? "Angle suivant" : "Next angle"}
            >
              <i className="fa-solid fa-chevron-right"></i>
            </button>
          )}
        </div>
      )}
    </section>
  );
}

export default GallerySection;
