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
    {[
      ['影音娱乐', [
        ['movies', '观影', '/movies'], ['shortDramas', '短剧', '/short-dramas'],
        ...(!isTenantEntry() ? [['adultVideos', '成人观影', '/services/adult'], ['modelPhotos', '模特写真', '/model-photos']] : []),
        ['music', '音乐', '/music'],
      ]],
      ['生活服务', [['hotels', '酒店', '/hotels'], ...serviceFeeds.map(item => [item.icon, item.label, item.path])]],
      ['资讯提醒', [['news', '东南亚大事件', '/announcements'], ...(!isTenantEntry() ? [['news', '内容专区', '/channel-posts'], ['location', '查车/查护照', '/check-alerts']] : []), ['subscriptions', '消息订阅', '/subscriptions']]],
      ['充值服务', [['membership', 'Telegram会员', '/membership'], ['phone', '柬埔寨话费', '/phone-topup']]],
    ].map(([title, items]) => <section key={title} className="service-group" aria-label={title}>
      <h2>{title}</h2>
      <div className="membership-panel service-quick-grid">
        {items.map(([icon, label, path]) => <Link key={path} to={path}>
          <ModuleIcon name={icon} />
          <span className={label.length > 2 ? 'service-long-label' : undefined}>{label}</span>
        </Link>)}
      </div>
    </section>)}
  </main>
}
