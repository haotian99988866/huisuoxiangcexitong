import { useEffect } from 'react'
import { Link } from 'react-router-dom'
import ModuleIcon from '../components/ModuleIcon'
import AccountHeader from '../components/AccountHeader'
import '../components/ui/ui.css'
import { bindBackButton } from '../utils/twa'
import { useModuleScroll } from '../utils/moduleState'
import { serviceFeeds } from '../utils/modules'
import { isTenantEntry } from '../utils/tenant'
import './Membership.css'

export default function Services() {
  useModuleScroll('services', true)
  useEffect(() => bindBackButton(null), [])
  return <main className="account-page membership-page services-page">
    <AccountHeader><header className="membership-header">
      <h1>服务中心</h1>
    </header></AccountHeader>
    <p className="consumption-intro">住宿、租车、娱乐、资讯与充值服务，一站直达</p>
    <section className="membership-panel service-quick-grid" aria-label="全部服务">
      {[
        ['movies', '观影', '/movies'],
        ['movies', '短剧', '/short-dramas'],
        ...(!isTenantEntry() ? [['movies', '成人观影', '/services/adult'], ['movies', '模特写真', '/model-photos']] : []),
        ['music', '音乐', '/music'],
        ['location', '酒店', '/hotels'],
        ...serviceFeeds.map(item => [item.icon, item.label, item.path]),
        ['announcements', '资讯', '/announcements'],
        ['announcements', '订阅', '/subscriptions'],
        ['membership', '会员', '/membership'],
        ['phone', '话费', '/phone-topup'],
      ].map(([icon, label, path]) => (
        <Link key={path} to={path}>
          <ModuleIcon name={icon} />
          <span className={label.length > 2 ? 'service-long-label' : undefined}>{label}</span>
        </Link>
      ))}
    </section>
  </main>
}
