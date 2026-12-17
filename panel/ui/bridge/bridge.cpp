#include <QDBusConnection>
#include <QDBusMessage>
#include <QDBusPendingCallWatcher>
#include <QDBusPendingReply>
#include <QJsonArray>
#include <QJsonDocument>
#include <QQmlExtensionPlugin>
#include <qqml.h>

class Metrics : public QObject
{
    Q_OBJECT
    Q_PROPERTY(QVariantList items READ items NOTIFY itemsChanged)

public:
    using QObject::QObject;
    QVariantList items() const { return m_items; }

    Q_INVOKABLE void refresh()
    {
        if (m_pending)
            return;
        m_pending = true;
        auto *watcher = new QDBusPendingCallWatcher(call("GetMetrics"), this);
        connect(watcher, &QDBusPendingCallWatcher::finished, this,
                [this](QDBusPendingCallWatcher *finished) {
            const QDBusPendingReply<QString> reply = *finished;
            finished->deleteLater();
            m_pending = false;
            QVariantList items;
            if (!reply.isError())
                items = QJsonDocument::fromJson(reply.value().toUtf8()).array().toVariantList();
            if (items != m_items) {
                m_items = items;
                emit itemsChanged();
            }
        });
    }

    Q_INVOKABLE void open(const QString &kind, int x, int y)
    {
        call("Open", {kind, x, y});
    }

    Q_INVOKABLE void openAnchored(const QString &kind, const QString &screen,
                                 const QString &edge, double x, double y)
    {
        call("OpenAnchored", {kind, screen, edge, x, y});
    }

signals:
    void itemsChanged();

private:
    static QDBusPendingCall call(const QString &method, const QVariantList &args = {})
    {
        auto message = QDBusMessage::createMethodCall("org.ukui.statmon",
            "/org/ukui/statmon/Panel", "org.ukui.statmon.Panel", method);
        message.setArguments(args);
        return QDBusConnection::sessionBus().asyncCall(message, 1500);
    }

    QVariantList m_items;
    bool m_pending = false;
};

class BridgePlugin : public QQmlExtensionPlugin
{
    Q_OBJECT
    Q_PLUGIN_METADATA(IID QQmlExtensionInterface_iid)

public:
    void registerTypes(const char *uri) override
    {
        qmlRegisterType<Metrics>(uri, 1, 0, "Metrics");
    }
};

#include "bridge.moc"
