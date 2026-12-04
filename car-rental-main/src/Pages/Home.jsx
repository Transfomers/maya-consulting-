import Hero from "../components/Hero";
import BookCar from "../components/BookCar";
import PromoCars from "../components/PromoCars";
import PlanTrip from "../components/PlanTrip";
import PickCar from "../components/PickCar";
import GallerySection from "../components/GallerySection";
import Banner from "../components/Banner";
import ChooseUs from "../components/ChooseUs";
import Testimonials from "../components/Testimonials";
import Faq from "../components/Faq";
import Download from "../components/Download";
import Footer from "../components/Footer";

function Home() {
  return (
    <div className="home-page-stack">
      <Hero />
      <BookCar />
      <PromoCars />
      <PlanTrip />
      <PickCar />
      <GallerySection />
      <Banner />
      <ChooseUs />
      <Testimonials />
      <Faq />
      <Download />
      <Footer />
    </div>
  );
}

export default Home;
