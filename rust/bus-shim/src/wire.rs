use std::{
    collections::HashMap,
    fs::File,
    io,
    sync::{Arc, Mutex as SyncMutex},
};

use rmcp::{
    model::{
        ClientJsonRpcMessage, ClientNotification, ClientRequest, ErrorCode, ErrorData, RequestId,
        ServerJsonRpcMessage, ServerResult,
    },
    service::RoleServer,
    transport::Transport,
};
use tokio::{
    fs,
    io::{AsyncBufReadExt, AsyncWrite, AsyncWriteExt, BufReader, BufWriter, Lines},
    sync::{Mutex, mpsc, oneshot},
};

use crate::hub::Hub;
use reqwest::Method;

pub struct Delivery {
    pub token: String,
    pub id: String,
}

enum Settlement {
    Delivery(Delivery, bool),
    Barrier(oneshot::Sender<()>),
}

pub struct Acks {
    pending: SyncMutex<HashMap<RequestId, Delivery>>,
    queue: mpsc::UnboundedSender<Settlement>,
}

impl Acks {
    pub fn worker(hub: Hub) -> Arc<Self> {
        let (queue, mut work) = mpsc::unbounded_channel();
        tokio::spawn(async move {
            while let Some(settlement) = work.recv().await {
                match settlement {
                    Settlement::Delivery(delivery, ack) => {
                        let action = if ack { "ack" } else { "cancel" };
                        let req = hub.request(
                            Method::POST,
                            &["v1", "deliveries", &delivery.id, action],
                            Some(&delivery.token),
                        );
                        if Hub::json(req, ack).await.is_err() {
                            eprintln!("agentbus: delivery {action} failed; lease will expire");
                        }
                    }
                    Settlement::Barrier(done) => {
                        let _ = done.send(());
                    }
                }
            }
        });
        Arc::new(Self {
            pending: SyncMutex::default(),
            queue,
        })
    }

    pub fn register(&self, id: RequestId, delivery: Delivery) {
        if let Ok(mut pending) = self.pending.lock() {
            pending.insert(id, delivery);
        }
    }

    fn settle(&self, id: &RequestId, ack: bool) {
        if let Ok(mut pending) = self.pending.lock()
            && let Some(delivery) = pending.remove(id)
        {
            let _ = self.queue.send(Settlement::Delivery(delivery, ack));
        }
    }

    pub async fn drain(&self) {
        if let Ok(mut pending) = self.pending.lock() {
            for (_, delivery) in pending.drain() {
                let _ = self.queue.send(Settlement::Delivery(delivery, false));
            }
        }
        let (done, wait) = oneshot::channel();
        if self.queue.send(Settlement::Barrier(done)).is_ok() {
            let _ = wait.await;
        }
    }
}

pub struct Stdio {
    input: Lines<BufReader<fs::File>>,
    output: Arc<Mutex<BufWriter<fs::File>>>,
    acks: Arc<Acks>,
    refuse_discover: bool,
}

impl Stdio {
    pub fn open(acks: Arc<Acks>, refuse_discover: bool) -> io::Result<Self> {
        use rustix::io::{FdFlags, fcntl_setfd};
        use rustix::{
            io::dup,
            stdio::{dup2_stdin, dup2_stdout, stderr, stdin, stdout},
        };

        let input = dup(stdin())?;
        let output = dup(stdout())?;
        fcntl_setfd(&input, FdFlags::CLOEXEC)?;
        fcntl_setfd(&output, FdFlags::CLOEXEC)?;
        dup2_stdin(File::open("/dev/null")?)?;
        dup2_stdout(stderr())?;
        Ok(Self {
            input: BufReader::new(fs::File::from_std(input.into())).lines(),
            output: Arc::new(Mutex::new(BufWriter::new(fs::File::from_std(
                output.into(),
            )))),
            acks,
            refuse_discover,
        })
    }
}

impl Transport<RoleServer> for Stdio {
    type Error = io::Error;

    fn send(
        &mut self,
        frame: ServerJsonRpcMessage,
    ) -> impl Future<Output = io::Result<()>> + Send + 'static {
        let output = self.output.clone();
        let acks = self.acks.clone();
        async move {
            let mut writer = output.lock().await;
            write_frame(&mut *writer, &frame, &acks).await
        }
    }

    async fn receive(&mut self) -> Option<ClientJsonRpcMessage> {
        while let Ok(Some(line)) = self.input.next_line().await {
            match serde_json::from_str::<ClientJsonRpcMessage>(&line) {
                Ok(frame) => {
                    if self.refuse_discover
                        && let ClientJsonRpcMessage::Request(request) = &frame
                        && matches!(request.request, ClientRequest::DiscoverRequest(_))
                    {
                        let error = ServerJsonRpcMessage::error(
                            ErrorData::new(ErrorCode::METHOD_NOT_FOUND, "Method not found", None),
                            Some(request.id.clone()),
                        );
                        if self.send(error).await.is_err() {
                            break;
                        }
                        continue;
                    }
                    if let ClientJsonRpcMessage::Notification(notification) = &frame
                        && let ClientNotification::CancelledNotification(cancel) =
                            &notification.notification
                        && let Some(id) = &cancel.params.request_id
                    {
                        self.acks.settle(id, false);
                    }
                    return Some(frame);
                }
                Err(_) => {
                    let error = ServerJsonRpcMessage::error(
                        ErrorData::parse_error("Parse error", None),
                        None,
                    );
                    if self.send(error).await.is_err() {
                        break;
                    }
                }
            }
        }
        None
    }

    async fn close(&mut self) -> io::Result<()> {
        Ok(())
    }
}

async fn write_frame(
    writer: &mut (impl AsyncWrite + Unpin),
    frame: &ServerJsonRpcMessage,
    acks: &Acks,
) -> io::Result<()> {
    let settle = match frame {
        ServerJsonRpcMessage::Response(response) => {
            let delivered = matches!(&response.result, ServerResult::CallToolResult(result) if result.is_error != Some(true));
            Some((&response.id, delivered))
        }
        ServerJsonRpcMessage::Error(error) => error.id.as_ref().map(|id| (id, false)),
        _ => None,
    };
    let mut bytes = serde_json::to_vec(frame).map_err(io::Error::other)?;
    bytes.push(b'\n');
    writer.write_all(&bytes).await?;
    writer.flush().await?;
    if let Some((id, delivered)) = settle {
        acks.settle(id, delivered);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, duplex};

    fn delivery() -> (
        Arc<Acks>,
        mpsc::UnboundedReceiver<Settlement>,
        ServerJsonRpcMessage,
    ) {
        let (queue, work) = mpsc::unbounded_channel();
        let acks = Arc::new(Acks {
            pending: SyncMutex::default(),
            queue,
        });
        let id = RequestId::Number(7);
        acks.register(
            id.clone(),
            Delivery {
                token: "test-token".into(),
                id: "test-delivery".into(),
            },
        );
        let frame =
            ServerJsonRpcMessage::response(ServerResult::CallToolResult(Default::default()), id);
        (acks, work, frame)
    }

    #[tokio::test]
    async fn blocked_flush_only_acks_after_the_full_frame() -> io::Result<()> {
        let (acks, mut work, frame) = delivery();
        let (out, mut input) = duplex(1);
        let write =
            tokio::spawn(async move { write_frame(&mut BufWriter::new(out), &frame, &acks).await });
        input.read_exact(&mut [0]).await?;
        assert!(work.try_recv().is_err());
        input.read_to_end(&mut Vec::new()).await?;
        write.await??;
        assert!(matches!(work.try_recv(), Ok(Settlement::Delivery(_, true))));
        Ok(())
    }

    #[tokio::test]
    async fn cancellation_wins_over_a_flush_in_progress() -> io::Result<()> {
        let (acks, mut work, frame) = delivery();
        let (out, mut input) = duplex(1);
        let writer_acks = acks.clone();
        let write = tokio::spawn(async move {
            write_frame(&mut BufWriter::new(out), &frame, &writer_acks).await
        });
        input.read_exact(&mut [0]).await?;
        acks.settle(&RequestId::Number(7), false);
        assert!(matches!(
            work.try_recv(),
            Ok(Settlement::Delivery(_, false))
        ));
        input.read_to_end(&mut Vec::new()).await?;
        write.await??;
        assert!(work.try_recv().is_err());
        Ok(())
    }

    #[tokio::test]
    async fn failed_flush_leaves_the_delivery_unacked() {
        let (acks, mut work, frame) = delivery();
        let (out, input) = duplex(1);
        drop(input);
        assert!(
            write_frame(&mut BufWriter::new(out), &frame, &acks)
                .await
                .is_err()
        );
        assert!(work.try_recv().is_err());
    }

    #[tokio::test]
    async fn reordered_frames_and_late_cancel_settle_only_matching_deliveries() -> io::Result<()> {
        let (acks, mut work, first) = delivery();
        let other_id = RequestId::String("other".into());
        acks.register(
            other_id.clone(),
            Delivery {
                token: "other-token".into(),
                id: "other-delivery".into(),
            },
        );
        let error = ServerJsonRpcMessage::error(
            ErrorData::internal_error("test response failed", None),
            Some(other_id),
        );
        let unsolicited = ServerJsonRpcMessage::response(
            ServerResult::CallToolResult(Default::default()),
            RequestId::Number(9),
        );

        write_frame(&mut tokio::io::sink(), &unsolicited, &acks).await?;
        assert!(work.try_recv().is_err());
        write_frame(&mut tokio::io::sink(), &error, &acks).await?;
        assert!(
            matches!(work.try_recv(), Ok(Settlement::Delivery(delivery, false))
            if delivery.id == "other-delivery" && delivery.token == "other-token")
        );
        write_frame(&mut tokio::io::sink(), &first, &acks).await?;
        acks.settle(&RequestId::Number(7), false);
        assert!(
            matches!(work.try_recv(), Ok(Settlement::Delivery(delivery, true))
            if delivery.id == "test-delivery" && delivery.token == "test-token")
        );
        assert!(work.try_recv().is_err());
        Ok(())
    }

    #[tokio::test]
    async fn drain_preserves_acked_frames_and_cancels_other_deliveries() -> io::Result<()> {
        let (acks, mut work, frame) = delivery();
        acks.register(
            RequestId::Number(8),
            Delivery {
                token: "test-token".into(),
                id: "unflushed".into(),
            },
        );
        write_frame(&mut tokio::io::sink(), &frame, &acks).await?;
        let drain = tokio::spawn(async move { acks.drain().await });
        assert!(
            matches!(work.recv().await, Some(Settlement::Delivery(delivery, true))
            if delivery.id == "test-delivery")
        );
        assert!(
            matches!(work.recv().await, Some(Settlement::Delivery(delivery, false))
            if delivery.id == "unflushed")
        );
        let Some(Settlement::Barrier(done)) = work.recv().await else {
            return Err(io::Error::other("shutdown did not enqueue its barrier"));
        };
        done.send(())
            .map_err(|_| io::Error::other("shutdown skipped its barrier"))?;
        drain.await?;
        Ok(())
    }
}
