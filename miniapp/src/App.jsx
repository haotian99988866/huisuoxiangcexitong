import { lazy, Suspense, useEffect, useRef } from 'react'
import { BrowserRouter as Router, Routes, Route, Navigate, useLocation, useNavigate } from 'react-router-dom'
import VenueList from './pages/VenueList'
import MovieList from './pages/MovieList'
import ShortDramas from './pages/ShortDramas'
import AdultVideos from './pages/AdultVideos'
import ModelPhotos from './pages/ModelPhotos'
import Recharge from './pages/Recharge'
import Membership from './pages/Membership'
import PhoneTopup from './pages/PhoneTopup'
import Personal from './pages/Personal'
import PersonalFinance from './pages/PersonalFinance'
import Admin from './pages/Admin'
import Music from './pages/Music'
import Announcements from './pages/Announcements'
import Services from './pages/Services'
import Subscriptions from './pages/Subscriptions'
import Hotels from './pages/Hotels'
import Orders from './pages/Orders'
import WalletHistory from './pages/WalletHistory'
import Consumption from './pages/Consumption'
import ChannelPosts from './pages/ChannelPosts'
import ContactProfileNotice from './components/ContactProfileNotice'
import AppNavigation from './components/AppNavigation'
import MusicPlayer from './components/MusicPlayer'
import { isTenantEntry } from './utils/tenant'
import { botServiceRoutes, modules, serviceFeeds } from './utils/modules'
import { deliveryArchivePath } from './utils/deliveryArchiveLink'
import TenantGate from './components/TenantGate'
import AnalyticsTracker from './components/AnalyticsTracker'
import './App.css'

const FinancePreview = lazy(() => import('./pages/FinancePreview'))

// 机器人按钮带 startapp=movies 时直接进入观影页
function StartParamRedirect() {
  const navigate = useNavigate()
  const applied = useRef(false)
  useEffect(() => {
    if (applied.current) return
    applied.current = true
    const param = window.Telegram?.WebApp?.initDataUnsafe?.start_param
    const archivePath = deliveryArchivePath(param)
    if (archivePath) {
      navigate(archivePath, { replace: true })
      return
    }
    if (/^customer_-?[1-9]\d{0,15}$/.test(param || '') && Number.isSafeInteger(Number(param.slice(9)))) {
      navigate(`/admin?customer=${param.slice(9)}`, { replace: true })
      return
    }
    if (/^playlist_[0-9a-f]{32}$/.test(param || '')) {
      navigate(`/music?playlist=${param.slice(9)}`, { replace: true })
      return
    }
    if (/^post_[0-9a-f]{32}$/.test(param || '')) {
      navigate(`/channel-posts/${param.slice(5)}`, { replace: true })
      return
    }
    const staffMatch = /^staff_(1|2|4|5|6)_([1-9]\d{0,15})$/.exec(param || '')
    if (staffMatch) {
      navigate(`/?module=venue&venue=${staffMatch[1]}&album=1&staff=${staffMatch[2]}`, { replace: true })
      return
    }
    const target = [...modules, ...botServiceRoutes].find(item => item.startParam === param && param)
    if (target) navigate(target.path, { replace: true })
  }, [navigate])
  return null
}

export default function App() {
  return (
    <Router>
      <TenantGate>
        <Content />
      </TenantGate>
    </Router>
  )
}

function Content() {
  const location = useLocation()
  const isPersonalFinance = location.pathname === '/personal-finance'
  if (isPersonalFinance && new URLSearchParams(location.search).get('preview') === 'layout') {
    return <Suspense fallback={<p role="status">正在加载账房预览…</p>}><FinancePreview /></Suspense>
  }
  const routes = (
    <>
      <StartParamRedirect />
      <Routes>
        <Route path="/" element={<VenueList />} />
        <Route path="/movies" element={<MovieList />} />
        <Route path="/short-dramas" element={<ShortDramas />} />
        <Route path="/services/adult" element={isTenantEntry() ? <Navigate to="/movies" replace /> : <AdultVideos />} />
        <Route path="/model-photos/*" element={isTenantEntry() ? <Navigate to="/movies" replace /> : <ModelPhotos />} />
        <Route path="/media" element={<Navigate to="/movies" replace />} />
        <Route path="/recharge" element={<Recharge />} />
        <Route path="/membership" element={<Membership />} />
        <Route path="/phone-topup" element={<PhoneTopup />} />
        <Route path="/personal" element={<Personal />} />
        <Route path="/personal-finance" element={<PersonalFinance />} />
        <Route path="/services" element={<Services />} />
        <Route path="/check-alerts" element={<Announcements checkAlerts />} />
        <Route path="/check-alerts/:id" element={<Announcements checkAlerts />} />
        {serviceFeeds.map(service => <Route key={service.key} path={service.path}
          element={<Announcements key={service.key} service={service} />} />)}
        {serviceFeeds.map(service => <Route key={`${service.key}-detail`} path={`${service.path}/:id`}
          element={<Announcements key={service.key} service={service} />} />)}
        <Route path="/subscriptions" element={<Subscriptions />} />
        <Route path="/hotels" element={<Hotels />} />
        <Route path="/orders" element={<Orders />} />
        <Route path="/orders/:orderId" element={<Orders />} />
        <Route path="/wallet-history" element={<WalletHistory />} />
        <Route path="/consumption" element={<Consumption />} />
        <Route path="/admin" element={<Admin />} />
        <Route path="/music" element={<Music />} />
        <Route path="/announcements" element={<Announcements />} />
        <Route path="/announcements/:id" element={<Announcements />} />
        <Route path="/channel-posts" element={isTenantEntry() ? <Navigate to="/services" replace /> : <ChannelPosts />} />
        <Route path="/channel-posts/:id" element={isTenantEntry() ? <Navigate to="/services" replace /> : <ChannelPosts />} />
        {/* 旧详情路由并入首页状态流，避免两套 UI */}
        <Route path="/venue/:id" element={<Navigate to="/" replace />} />
        <Route path="/venue/:venue_id/technicians" element={<Navigate to="/" replace />} />
      </Routes>
    </>
  )
  return <div className="ink-app">
    <AnalyticsTracker />
    <ContactProfileNotice />
    {isTenantEntry() ? routes : <MusicPlayer>
      {isPersonalFinance ? routes : <AppNavigation>{routes}</AppNavigation>}
    </MusicPlayer>}
  </div>
}