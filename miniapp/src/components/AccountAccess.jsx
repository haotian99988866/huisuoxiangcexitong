import { isTelegramMemberEntry } from '../utils/membership'

export default function AccountAccess({ loading, startParam }) {
  if (loading) return <p role="status">正在识别你的账户…</p>
  const telegram = isTelegramMemberEntry()
  return <section className="membership-panel">
    <h2>{telegram ? '账户识别未完成' : startParam ? '在 Telegram 中使用' : '登录我的账户'}</h2>
    {telegram ? <>
      <p>请重新打开 Telegram 小程序，无需输入密码。</p>
      <button type="button" onClick={() => window.location.reload()}>重新识别账户</button>
    </> : startParam ? <>
      <p>请从机器人小程序打开，账户由 Telegram 自动识别，无需输入密码。</p>
      <a className="account-primary-link" href={`https://t.me/haotianzhaopian_bot?startapp=${startParam}`}>在 Telegram 中打开</a>
      <details className="account-details"><summary>在浏览器使用</summary>
        <p>向机器人发送 /member，打开专属登录链接。链接一次有效，10分钟过期，请勿转发；网站会话24小时有效，无需提供密码或验证码。</p>
        <a href="https://t.me/haotianzhaopian_bot" target="_blank" rel="noreferrer">前往机器人</a>
      </details>
      <div className="membership-actions"><button type="button" onClick={() => window.location.reload()}>重新读取账户</button></div>
    </> : <>
      <p>向机器人发送 /member，打开专属登录链接。</p>
      <a className="account-primary-link" href="https://t.me/haotianzhaopian_bot" target="_blank" rel="noreferrer">前往 Telegram 登录</a>
      <details className="account-details"><summary>登录安全说明</summary><p>链接一次有效，10分钟过期，请勿转发。网站会话24小时有效，无需提供密码或验证码。</p></details>
      <div className="membership-actions"><button type="button" onClick={() => window.location.reload()}>重新读取账户</button></div>
    </>}
  </section>
}
